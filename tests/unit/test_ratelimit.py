"""Tests for Redis token-bucket and connection rate limiting."""

import math
from typing import Any

import pytest

from duco_server.gateway.ratelimit import (
    ConnectionLimiter,
    RateLimiter,
    RateLimitPolicy,
)


class FakeRateLimitRedis:
    """Emulates the rate-limit Lua scripts with Python state."""

    def __init__(self) -> None:
        self.buckets: dict[str, tuple[float, float]] = {}
        self.connections: dict[str, int] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> object:
        assert numkeys == 1
        key = keys_and_args[0]
        if "HMGET" in script:
            capacity = float(keys_and_args[1])
            refill = float(keys_and_args[2])
            now = float(keys_and_args[3])
            cost = float(keys_and_args[4])
            ttl = int(keys_and_args[5])
            self.calls.append(("bucket", key, capacity, refill, now, cost, ttl))
            tokens, ts = self.buckets.get(key, (capacity, now))
            if now > ts:
                tokens = min(capacity, tokens + (now - ts) * refill)
            allowed = 0
            retry_after = 0
            if tokens >= cost:
                tokens -= cost
                allowed = 1
            elif refill > 0:
                retry_after = math.ceil((cost - tokens) / refill)
            self.buckets[key] = (tokens, now)
            return [allowed, math.floor(tokens), retry_after]

        if "INCR" in script:
            max_connections = int(keys_and_args[1])
            ttl = int(keys_and_args[2])
            self.calls.append(("acquire", key, max_connections, ttl))
            current = self.connections.get(key, 0) + 1
            if current > max_connections:
                return 0
            self.connections[key] = current
            return 1

        if "DECR" in script:
            self.calls.append(("release", key))
            current = self.connections.get(key, 1) - 1
            if current <= 0:
                self.connections.pop(key, None)
                return 0
            self.connections[key] = current
            return current

        raise AssertionError("unexpected script")


class BadResponseRedis:
    """Returns invalid script response types."""

    def __init__(self, response: object) -> None:
        self.response = response

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> object:
        return self.response


def test_policy_and_connection_limiter_validation() -> None:
    with pytest.raises(ValueError, match="capacity"):
        RateLimitPolicy(capacity=0, refill_per_second=1.0)
    with pytest.raises(ValueError, match="refill"):
        RateLimitPolicy(capacity=1, refill_per_second=0.0)

    redis = FakeRateLimitRedis()
    with pytest.raises(ValueError, match="max connections"):
        ConnectionLimiter(redis, max_connections_per_ip=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="TTL"):
        ConnectionLimiter(redis, ttl_seconds=0)  # type: ignore[arg-type]


async def test_cost_validation() -> None:
    limiter = RateLimiter(FakeRateLimitRedis())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cost"):
        await limiter.check_ip("127.0.0.1", cost=0)
    with pytest.raises(ValueError, match="cost"):
        await limiter.check_user("alice", cost=-1)


async def test_token_bucket_per_ip_refills_over_time() -> None:
    redis = FakeRateLimitRedis()
    now = [1000.0]
    policy = RateLimitPolicy(capacity=2, refill_per_second=1.0)
    limiter = RateLimiter(
        redis,  # type: ignore[arg-type]
        ip_policy=policy,
        clock=lambda: now[0],
    )

    first = await limiter.check_ip("127.0.0.1")
    assert (first.allowed, first.remaining, first.retry_after_seconds) == (True, 1, 0)

    second = await limiter.check_ip("127.0.0.1")
    assert (second.allowed, second.remaining, second.retry_after_seconds) == (True, 0, 0)

    denied = await limiter.check_ip("127.0.0.1")
    assert (denied.allowed, denied.remaining, denied.retry_after_seconds) == (False, 0, 1)

    now[0] = 1000.5
    still_denied = await limiter.check_ip("127.0.0.1")
    assert still_denied.allowed is False
    assert still_denied.retry_after_seconds == 1

    now[0] = 1001.0
    refilled = await limiter.check_ip("127.0.0.1")
    assert (refilled.allowed, refilled.remaining) == (True, 0)

    assert redis.calls[0] == (
        "bucket",
        "rl:ip:127.0.0.1",
        2.0,
        1.0,
        1000.0,
        1.0,
        4,
    )


async def test_token_bucket_per_user_and_cost() -> None:
    redis = FakeRateLimitRedis()
    policy = RateLimitPolicy(capacity=2, refill_per_second=0.5)
    limiter = RateLimiter(
        redis,  # type: ignore[arg-type]
        user_policy=policy,
        clock=lambda: 2000.0,
    )

    allowed = await limiter.check_user("alice", cost=2)
    assert (allowed.allowed, allowed.remaining) == (True, 0)

    denied = await limiter.check_user("alice")
    assert denied.allowed is False
    assert denied.retry_after_seconds == 2

    other_user = await limiter.check_user("bob")
    assert other_user.allowed is True
    assert "rl:user:alice" in redis.buckets
    assert "rl:user:bob" in redis.buckets


async def test_check_uses_custom_scope_and_policy() -> None:
    redis = FakeRateLimitRedis()
    limiter = RateLimiter(redis, clock=lambda: 1000.0)  # type: ignore[arg-type]
    policy = RateLimitPolicy(capacity=1, refill_per_second=1.0)

    first = await limiter.check("promo", "emails", policy=policy)
    second = await limiter.check("promo", "emails", policy=policy)

    assert first.allowed is True
    assert second.allowed is False
    assert second.retry_after_seconds == 1
    assert "rl:promo:emails" in redis.buckets


def test_ipv6_limits_are_grouped_by_64() -> None:
    from duco_server.gateway.ratelimit import limit_ip_identity

    assert limit_ip_identity("2001:db8:1:2::1") == "2001:db8:1:2::/64"
    assert limit_ip_identity("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert limit_ip_identity("2001:db8:1:3::1") == "2001:db8:1:3::/64"
    assert limit_ip_identity("127.0.0.1") == "127.0.0.1"


async def test_connection_limiter_acquire_release() -> None:
    redis = FakeRateLimitRedis()
    limiter = ConnectionLimiter(
        redis,  # type: ignore[arg-type]
        max_connections_per_ip=2,
        ttl_seconds=60,
    )

    assert await limiter.acquire("127.0.0.1") is True
    assert await limiter.acquire("127.0.0.1") is True
    assert await limiter.acquire("127.0.0.1") is False
    assert await limiter.acquire("127.0.0.2") is True
    assert redis.connections == {"rl:conn:127.0.0.1": 2, "rl:conn:127.0.0.2": 1}

    await limiter.release("127.0.0.1")
    assert await limiter.acquire("127.0.0.1") is True
    assert redis.calls[0] == ("acquire", "rl:conn:127.0.0.1", 2, 60)
    assert redis.calls[-1] == ("acquire", "rl:conn:127.0.0.1", 2, 60)

    await limiter.release("127.0.0.1")
    await limiter.release("127.0.0.2")
    await limiter.release("127.0.0.2")
    assert redis.connections == {"rl:conn:127.0.0.1": 1}


async def test_unexpected_script_responses_raise() -> None:
    limiter = RateLimiter(BadResponseRedis("invalid"))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="rate limit"):
        await limiter.check_ip("127.0.0.1")

    malformed = RateLimiter(BadResponseRedis([1, 2]))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="rate limit"):
        await malformed.check_ip("127.0.0.1")

    connections = ConnectionLimiter(BadResponseRedis("invalid"))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="connection limit"):
        await connections.acquire("127.0.0.1")
    with pytest.raises(RuntimeError, match="connection release"):
        await connections.release("127.0.0.1")
