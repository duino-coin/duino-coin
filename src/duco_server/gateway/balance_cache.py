"""Redis cache for account balances with a short TTL."""

from decimal import Decimal, InvalidOperation
from typing import Final

from redis.asyncio import Redis as AsyncRedis

from duco_server.infra.redis import balance_key

DEFAULT_BALANCE_CACHE_TTL_SECONDS: Final = 5


def format_balance(balance: Decimal) -> str:
    """Format a balance without scientific notation or insignificant trailing zeros."""
    text = format(balance, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class BalanceCache:
    """Read and write `balance:{username}` entries in Redis."""

    def __init__(
        self,
        redis: AsyncRedis,
        *,
        ttl_seconds: int = DEFAULT_BALANCE_CACHE_TTL_SECONDS,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("balance cache TTL must be positive")
        self._redis = redis
        self._ttl_seconds = ttl_seconds

    async def get(self, username: str) -> Decimal | None:
        """Return a cached balance, treating malformed entries as misses."""
        raw_value = await self._redis.get(balance_key(username))
        if raw_value is None:
            return None
        if isinstance(raw_value, bytes):
            raw_value = raw_value.decode("utf-8", errors="replace")
        try:
            return Decimal(raw_value)
        except InvalidOperation:
            await self.invalidate(username)
            return None

    async def set(self, username: str, balance: Decimal) -> None:
        """Cache a balance with the configured TTL."""
        await self._redis.set(
            balance_key(username),
            format_balance(balance),
            ex=self._ttl_seconds,
        )

    async def invalidate(self, username: str) -> None:
        """Drop a cached balance so the next read reloads from PostgreSQL."""
        await self._redis.delete(balance_key(username))
