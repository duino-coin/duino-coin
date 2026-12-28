"""Redis-backed session tokens with TTL."""

import secrets
from dataclasses import dataclass
from typing import Final

from redis.asyncio import Redis as AsyncRedis

from duco_server.infra.redis import session_key

DEFAULT_SESSION_TTL_SECONDS: Final = 24 * 60 * 60
TOKEN_BYTES: Final = 32
MAX_TOKEN_ATTEMPTS: Final = 3


@dataclass(frozen=True, slots=True)
class Session:
    """Authenticated session resolved from a token."""

    username: str


class SessionStore:
    """Create, resolve and revoke random session tokens in Redis."""

    def __init__(
        self,
        redis: AsyncRedis,
        *,
        ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("session TTL must be positive")
        self._redis = redis
        self._ttl_seconds = ttl_seconds

    async def create(self, username: str) -> str:
        """Create a new session token for a username."""
        if not username:
            raise ValueError("username must not be empty")

        for _ in range(MAX_TOKEN_ATTEMPTS):
            token = secrets.token_urlsafe(TOKEN_BYTES)
            stored = await self._redis.set(
                session_key(token),
                username,
                ex=self._ttl_seconds,
                nx=True,
            )
            if stored:
                return token

        raise RuntimeError("unable to allocate a unique session token")

    async def get(self, token: str) -> Session | None:
        """Resolve a session token, returning None when missing or expired."""
        if not token:
            return None
        username = await self._redis.get(session_key(token))
        if username is None:
            return None
        if isinstance(username, bytes):
            username = username.decode("utf-8")
        return Session(username=username)

    async def revoke(self, token: str) -> bool:
        """Delete a session token, returning whether it existed."""
        if not token:
            return False
        deleted = await self._redis.delete(session_key(token))
        return bool(deleted)
