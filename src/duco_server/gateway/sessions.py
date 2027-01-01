"""Redis-backed session tokens with TTL and per-user session index."""

import secrets
from dataclasses import dataclass
from typing import Final

from redis.asyncio import Redis as AsyncRedis

from duco_server.infra.redis import (
    RATE_LIMIT_PREFIX,
    SESSION_PREFIX,
    SESSION_USER_PREFIX,
    session_key,
    session_user_key,
)

DEFAULT_SESSION_TTL_SECONDS: Final = 24 * 60 * 60
TOKEN_BYTES: Final = 32
MAX_TOKEN_ATTEMPTS: Final = 3

_CREATE_SESSION_SCRIPT: Final = """
local created = redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[2], "NX")
if not created then
    return 0
end
redis.call("SADD", KEYS[2], ARGV[3])
redis.call("EXPIRE", KEYS[2], ARGV[2])
return 1
"""

_REVOKE_SESSION_SCRIPT: Final = """
local username = redis.call("GET", KEYS[1])
if not username then
    return 0
end
redis.call("DEL", KEYS[1])
redis.call("SREM", ARGV[1] .. username, ARGV[2])
return 1
"""

_REVOKE_USER_SESSIONS_SCRIPT: Final = """
local tokens = redis.call("SMEMBERS", KEYS[1])
local removed = 0
for _, token in ipairs(tokens) do
    if redis.call("DEL", ARGV[1] .. token) == 1 then
        removed = removed + 1
    end
end
redis.call("DEL", KEYS[1])
return removed
"""

_REVOKE_OTHER_SESSIONS_SCRIPT: Final = """
local tokens = redis.call("SMEMBERS", KEYS[1])
local removed = 0
for _, token in ipairs(tokens) do
    if token ~= ARGV[2] then
        if redis.call("DEL", ARGV[1] .. token) == 1 then
            removed = removed + 1
        end
        redis.call("SREM", KEYS[1], token)
    end
end
return removed
"""


@dataclass(frozen=True, slots=True)
class Session:
    """Authenticated session resolved from a token."""

    username: str


class SessionStore:
    """Create, resolve, revoke and invalidate random session tokens in Redis."""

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
        """Create a new session token and index it under the username."""
        if not username:
            raise ValueError("username must not be empty")

        for _ in range(MAX_TOKEN_ATTEMPTS):
            token = secrets.token_urlsafe(TOKEN_BYTES)
            raw_result: object = await self._redis.eval(
                _CREATE_SESSION_SCRIPT,
                2,
                session_key(token),
                session_user_key(username),
                username,
                str(self._ttl_seconds),
                token,
            )
            if not isinstance(raw_result, int):
                raise RuntimeError("unexpected session create script response")
            if raw_result == 1:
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
        """Delete a session token and remove it from the username index."""
        if not token:
            return False
        raw_result: object = await self._redis.eval(
            _REVOKE_SESSION_SCRIPT,
            1,
            session_key(token),
            SESSION_USER_PREFIX,
            token,
        )
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected session revoke script response")
        return bool(raw_result)

    async def revoke_user_sessions(self, username: str) -> int:
        """Atomically delete every active session token indexed for a username."""
        if not username:
            return 0
        raw_result: object = await self._redis.eval(
            _REVOKE_USER_SESSIONS_SCRIPT,
            1,
            session_user_key(username),
            SESSION_PREFIX,
        )
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected user session revoke script response")
        return raw_result

    async def revoke_other_sessions(self, username: str, keep_token: str) -> int:
        """Delete every session for a username except the caller's current token."""
        if not username:
            return 0
        raw_result: object = await self._redis.eval(
            _REVOKE_OTHER_SESSIONS_SCRIPT,
            1,
            session_user_key(username),
            SESSION_PREFIX,
            keep_token,
        )
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected user session revoke script response")
        return raw_result

    async def count_user_sessions(self, username: str) -> int:
        """Return how many session tokens are currently indexed for a username."""
        if not username:
            return 0
        raw_result: object = await self._redis.scard(session_user_key(username))
        if not isinstance(raw_result, int):
            raise RuntimeError("unexpected user session count response")
        return raw_result

    async def count_active_sessions(self) -> int:
        """Return the number of live session tokens across all users."""
        count = 0
        async for key in self._redis.scan_iter(match=f"{SESSION_PREFIX}*"):
            text = key.decode("utf-8") if isinstance(key, bytes) else str(key)
            if not text.startswith(SESSION_USER_PREFIX):
                count += 1
        return count

    async def active_connection_count(self) -> int:
        """Return the sum of active per-IP gateway connection counters."""
        count = 0
        async for key in self._redis.scan_iter(match=f"{RATE_LIMIT_PREFIX}conn:*"):
            raw = await self._redis.get(key)
            if raw is None:
                continue
            try:
                count += max(0, int(raw))
            except (TypeError, ValueError):
                continue
        return count
