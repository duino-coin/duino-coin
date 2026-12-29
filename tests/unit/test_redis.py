"""Tests for Redis client configuration and key namespaces."""

from redis.asyncio import Redis as AsyncRedis

from duco_server.infra.redis import (
    DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS,
    DEFAULT_SOCKET_TIMEOUT_SECONDS,
    balance_key,
    create_redis_client,
    job_key,
    miner_key,
    promo_failed_key,
    promo_queue_key,
    rate_limit_key,
    session_key,
    session_user_key,
)


def test_key_namespaces() -> None:
    assert session_key("abc") == "session:abc"
    assert session_user_key("alice") == "session:user:alice"
    assert rate_limit_key("ip", "127.0.0.1") == "rl:ip:127.0.0.1"
    assert rate_limit_key("user", "alice") == "rl:user:alice"
    assert balance_key("alice") == "balance:alice"
    assert miner_key("thread-1") == "miner:thread-1"
    assert job_key("job-1") == "job:job-1"
    assert promo_queue_key() == "promo:queue"
    assert promo_failed_key() == "promo:failed"


async def test_create_redis_client_configures_timeouts() -> None:
    client = create_redis_client("redis://localhost:6379/0")
    try:
        assert isinstance(client, AsyncRedis)
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["decode_responses"] is True
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["socket_connect_timeout"] == DEFAULT_SOCKET_TIMEOUT_SECONDS
        assert kwargs["socket_timeout"] == DEFAULT_SOCKET_TIMEOUT_SECONDS
        assert kwargs["health_check_interval"] == DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS
    finally:
        await client.aclose()
