"""Redis token-bucket rate limiting per IP and per user."""

import hashlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv6Address, IPv6Network, ip_address
from typing import Final

from redis.asyncio import Redis as AsyncRedis

from duco_server.infra.redis import rate_limit_key

DEFAULT_IP_CAPACITY: Final = 60
DEFAULT_IP_REFILL_PER_SECOND: Final = 1.0
DEFAULT_USER_CAPACITY: Final = 30
DEFAULT_USER_REFILL_PER_SECOND: Final = 0.5
DEFAULT_MAX_CONNECTIONS_PER_IP: Final = 20
DEFAULT_CONNECTION_TTL_SECONDS: Final = 120
DEFAULT_CONNECTION_RENEW_SECONDS: Final = 30.0

_BUCKET_LUA: Final = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])

local state = redis.call("HMGET", key, "tokens", "ts")
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil then
    tokens = capacity
end
if ts == nil then
    ts = now
end
if now > ts then
    tokens = math.min(capacity, tokens + (now - ts) * refill)
end

local allowed = 0
local retry_after = 0
if tokens >= cost then
    tokens = tokens - cost
    allowed = 1
elseif refill > 0 then
    retry_after = math.ceil((cost - tokens) / refill)
end

redis.call("HSET", key, "tokens", tokens, "ts", now)
if ttl > 0 then
    redis.call("EXPIRE", key, ttl)
end
return {allowed, math.floor(tokens), retry_after}
"""

_ACQUIRE_CONNECTION_SCRIPT: Final = """
local key = KEYS[1]
local max_connections = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])

local current = redis.call("INCR", key)
if current > max_connections then
    redis.call("DECR", key)
    return 0
end
if ttl > 0 then
    redis.call("EXPIRE", key, ttl)
end
return 1
"""

_RELEASE_CONNECTION_SCRIPT: Final = """
local key = KEYS[1]
local current = redis.call("DECR", key)
if current <= 0 then
    redis.call("DEL", key)
    return 0
end
return current
"""

_RENEW_CONNECTION_SCRIPT: Final = """
local key = KEYS[1]
if redis.call("EXISTS", key) == 1 then
    redis.call("EXPIRE", key, tonumber(ARGV[1]))
    return 1
end
return 0
"""


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """Token-bucket capacity and refill rate."""

    capacity: int
    refill_per_second: float

    def __post_init__(self) -> None:
        if self.capacity <= 0:
            raise ValueError("rate limit capacity must be positive")
        if self.refill_per_second <= 0:
            raise ValueError("rate limit refill must be positive")


DEFAULT_IP_POLICY: Final = RateLimitPolicy(
    capacity=DEFAULT_IP_CAPACITY,
    refill_per_second=DEFAULT_IP_REFILL_PER_SECOND,
)
DEFAULT_USER_POLICY: Final = RateLimitPolicy(
    capacity=DEFAULT_USER_CAPACITY,
    refill_per_second=DEFAULT_USER_REFILL_PER_SECOND,
)
DEFAULT_SEND_POLICY: Final = RateLimitPolicy(
    capacity=30,
    refill_per_second=1.0,
)
DEFAULT_POOL_SYNC_POLICY: Final = RateLimitPolicy(
    capacity=120,
    refill_per_second=2.0,
)
DEFAULT_POOL_AUTH_FAILURE_POLICY: Final = RateLimitPolicy(
    capacity=20,
    refill_per_second=0.2,
)
DEFAULT_LOOKUP_POLICY: Final = RateLimitPolicy(
    capacity=120,
    refill_per_second=2.0,
)


def pool_rate_identity(identifier: str) -> str:
    """Hash pool identifiers so legacy credential-like IDs never enter Redis keys."""
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:32]


def limit_ip_identity(ip_addr: str) -> str:
    """Collapse IPv6 addresses to their /64 so rotating addresses cannot bypass limits."""
    try:
        address = ip_address(ip_addr.strip())
    except (AttributeError, ValueError):
        return ip_addr
    if isinstance(address, IPv6Address):
        return str(IPv6Network((address, 64), strict=False))
    return str(address)


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    """Outcome of one token-bucket check."""

    allowed: bool
    remaining: int
    retry_after_seconds: int


class RateLimiter:
    """Atomic token-bucket limiter backed by Redis."""

    def __init__(
        self,
        redis: AsyncRedis,
        *,
        ip_policy: RateLimitPolicy = DEFAULT_IP_POLICY,
        user_policy: RateLimitPolicy = DEFAULT_USER_POLICY,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._ip_policy = ip_policy
        self._user_policy = user_policy
        self._clock = clock

    async def check_ip(self, ip_addr: str, *, cost: int = 1) -> RateLimitResult:
        """Consume tokens from the per-IP bucket."""
        return await self._consume(
            rate_limit_key("ip", limit_ip_identity(ip_addr)),
            self._ip_policy,
            cost=cost,
        )

    async def check_user(self, username: str, *, cost: int = 1) -> RateLimitResult:
        """Consume tokens from the per-user bucket."""
        return await self._consume(
            rate_limit_key("user", username),
            self._user_policy,
            cost=cost,
        )

    async def check(
        self,
        scope: str,
        identifier: str,
        *,
        policy: RateLimitPolicy,
        cost: int = 1,
    ) -> RateLimitResult:
        """Consume tokens from a named bucket with an explicit rate-limit policy."""
        return await self._consume(
            rate_limit_key(scope, identifier),
            policy,
            cost=cost,
        )

    async def _consume(
        self,
        key: str,
        policy: RateLimitPolicy,
        *,
        cost: int,
    ) -> RateLimitResult:
        if cost <= 0:
            raise ValueError("rate limit cost must be positive")

        ttl_seconds = max(
            1,
            math.ceil((policy.capacity / policy.refill_per_second) * 2),
        )
        raw_result: object = await self._redis.eval(
            _BUCKET_LUA,
            1,
            key,
            str(policy.capacity),
            str(policy.refill_per_second),
            str(self._clock()),
            str(cost),
            str(ttl_seconds),
        )
        if not isinstance(raw_result, list | tuple) or len(raw_result) != 3:
            raise RuntimeError("unexpected rate limit script response")

        return RateLimitResult(
            allowed=bool(int(raw_result[0])),
            remaining=int(raw_result[1]),
            retry_after_seconds=int(raw_result[2]),
        )


class ConnectionLimiter:
    """Per-IP concurrent connection limiter backed by Redis."""

    def __init__(
        self,
        redis: AsyncRedis,
        *,
        max_connections_per_ip: int = DEFAULT_MAX_CONNECTIONS_PER_IP,
        ttl_seconds: int = DEFAULT_CONNECTION_TTL_SECONDS,
    ) -> None:
        if max_connections_per_ip <= 0:
            raise ValueError("max connections per IP must be positive")
        if ttl_seconds <= 0:
            raise ValueError("connection TTL must be positive")
        self._redis = redis
        self._max_connections = max_connections_per_ip
        self._ttl_seconds = ttl_seconds

    async def acquire(self, ip_addr: str) -> bool:
        """Reserve a connection slot for an IP address."""
        raw_result: object = await self._redis.eval(
            _ACQUIRE_CONNECTION_SCRIPT,
            1,
            rate_limit_key("conn", limit_ip_identity(ip_addr)),
            str(self._max_connections),
            str(self._ttl_seconds),
        )
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected connection limit script response")
        return bool(raw_result)

    async def release(self, ip_addr: str) -> None:
        """Release a connection slot for an IP address."""
        raw_result: object = await self._redis.eval(
            _RELEASE_CONNECTION_SCRIPT,
            1,
            rate_limit_key("conn", limit_ip_identity(ip_addr)),
        )
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected connection release script response")

    async def renew(self, ip_addr: str) -> bool:
        """Refresh the expiry of a live connection slot."""
        raw_result: object = await self._redis.eval(
            _RENEW_CONNECTION_SCRIPT,
            1,
            rate_limit_key("conn", limit_ip_identity(ip_addr)),
            str(self._ttl_seconds),
        )
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected connection renew script response")
        return bool(raw_result)
