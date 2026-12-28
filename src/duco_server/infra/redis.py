"""Redis asyncio client and key namespaces."""

from typing import Final

from redis.asyncio import Redis as AsyncRedis

SESSION_PREFIX: Final = "session:"
SESSION_USER_PREFIX: Final = "session:user:"
RATE_LIMIT_PREFIX: Final = "rl:"
BALANCE_PREFIX: Final = "balance:"
MINER_PREFIX: Final = "miner:"
JOB_PREFIX: Final = "job:"

DEFAULT_SOCKET_TIMEOUT_SECONDS: Final = 5.0
DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS: Final = 30


def session_key(token: str) -> str:
    """Build the Redis key for a session token."""
    return f"{SESSION_PREFIX}{token}"


def session_user_key(username: str) -> str:
    """Build the Redis set key indexing session tokens by username."""
    return f"{SESSION_USER_PREFIX}{username}"


def rate_limit_key(scope: str, identifier: str) -> str:
    """Build the Redis key for a rate-limit bucket."""
    return f"{RATE_LIMIT_PREFIX}{scope}:{identifier}"


def balance_key(username: str) -> str:
    """Build the Redis key for a cached account balance."""
    return f"{BALANCE_PREFIX}{username}"


def miner_key(thread_id: str) -> str:
    """Build the Redis key for an active miner."""
    return f"{MINER_PREFIX}{thread_id}"


def job_key(job_id: str) -> str:
    """Build the Redis key for a mining job."""
    return f"{JOB_PREFIX}{job_id}"


def create_redis_client(url: str) -> AsyncRedis:
    """Create a configured asyncio Redis client without opening a connection."""
    return AsyncRedis.from_url(
        url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=DEFAULT_SOCKET_TIMEOUT_SECONDS,
        socket_timeout=DEFAULT_SOCKET_TIMEOUT_SECONDS,
        health_check_interval=DEFAULT_HEALTH_CHECK_INTERVAL_SECONDS,
    )
