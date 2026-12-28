"""Tests for Redis-backed session tokens."""

from typing import Any

import pytest

from duco_server.gateway.sessions import (
    DEFAULT_SESSION_TTL_SECONDS,
    Session,
    SessionStore,
)


class FakeRedis:
    """Minimal async Redis fake for session tests."""

    def __init__(self) -> None:
        self.values: dict[str, str | bytes] = {}
        self.ttls: dict[str, int | None] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool | None:
        self.calls.append(("set", key, value, ex, nx))
        if nx and key in self.values:
            return None
        self.values[key] = value
        self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | bytes | None:
        self.calls.append(("get", key))
        return self.values.get(key)

    async def delete(self, key: str) -> int:
        self.calls.append(("delete", key))
        return 1 if self.values.pop(key, None) is not None else 0


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


async def test_rejects_invalid_ttl_and_empty_username(fake_redis: FakeRedis) -> None:
    with pytest.raises(ValueError, match="TTL"):
        SessionStore(fake_redis, ttl_seconds=0)  # type: ignore[arg-type]

    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="username"):
        await store.create("")


async def test_create_get_and_revoke_session(
    fake_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "duco_server.gateway.sessions.secrets.token_urlsafe",
        lambda size: "fixed-token",
    )
    store = SessionStore(fake_redis, ttl_seconds=120)  # type: ignore[arg-type]

    token = await store.create("alice")
    assert token == "fixed-token"
    assert fake_redis.values == {"session:fixed-token": "alice"}
    assert fake_redis.ttls == {"session:fixed-token": 120}
    assert ("set", "session:fixed-token", "alice", 120, True) in fake_redis.calls

    assert await store.get(token) == Session(username="alice")

    assert await store.revoke(token) is True
    assert await store.get(token) is None
    assert await store.revoke(token) is False


async def test_default_ttl_is_used(fake_redis: FakeRedis) -> None:
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    token = await store.create("alice")
    assert fake_redis.ttls[f"session:{token}"] == DEFAULT_SESSION_TTL_SECONDS


async def test_get_decodes_bytes_username(fake_redis: FakeRedis) -> None:
    fake_redis.values["session:bytes-token"] = b"alice"
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    assert await store.get("bytes-token") == Session(username="alice")


async def test_empty_token_skips_redis(fake_redis: FakeRedis) -> None:
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    assert await store.get("") is None
    assert await store.revoke("") is False
    assert fake_redis.calls == []


async def test_collision_retries_with_new_token(
    fake_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = iter(["first-token", "second-token"])
    monkeypatch.setattr(
        "duco_server.gateway.sessions.secrets.token_urlsafe",
        lambda size: next(tokens),
    )
    fake_redis.values["session:first-token"] = "existing-user"
    store = SessionStore(fake_redis)  # type: ignore[arg-type]

    token = await store.create("alice")
    assert token == "second-token"
    assert fake_redis.values["session:first-token"] == "existing-user"
    assert fake_redis.values["session:second-token"] == "alice"


async def test_collision_exhaustion_raises(
    fake_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "duco_server.gateway.sessions.secrets.token_urlsafe",
        lambda size: "collision",
    )
    fake_redis.values["session:collision"] = "existing-user"
    store = SessionStore(fake_redis)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="unique session token"):
        await store.create("alice")
    assert len(fake_redis.calls) == 3
