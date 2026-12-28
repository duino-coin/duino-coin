"""Tests for Redis-backed session tokens."""

from typing import Any

import pytest

from duco_server.gateway.sessions import (
    DEFAULT_SESSION_TTL_SECONDS,
    Session,
    SessionStore,
)


class FakeRedis:
    """Minimal async Redis fake emulating the session Lua scripts."""

    def __init__(self) -> None:
        self.values: dict[str, str | bytes] = {}
        self.sets: dict[str, set[str]] = {}
        self.ttls: dict[str, int | None] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def get(self, key: str) -> str | bytes | None:
        self.calls.append(("get", key))
        return self.values.get(key)

    async def scard(self, key: str) -> int:
        self.calls.append(("scard", key))
        return len(self.sets.get(key, set()))

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        self.calls.append(("eval", script, numkeys, keys_and_args))
        if "SADD" in script:
            token_key, user_key, username, ttl, token = keys_and_args
            assert numkeys == 2
            if token_key in self.values:
                return 0
            self.values[token_key] = username
            self.ttls[token_key] = int(ttl)
            self.sets.setdefault(user_key, set()).add(token)
            self.ttls[user_key] = int(ttl)
            return 1
        if "SMEMBERS" in script:
            user_key, prefix = keys_and_args
            assert numkeys == 1
            tokens = self.sets.pop(user_key, set())
            self.ttls.pop(user_key, None)
            removed = 0
            for token in tokens:
                token_key = f"{prefix}{token}"
                if self.values.pop(token_key, None) is not None:
                    self.ttls.pop(token_key, None)
                    removed += 1
            return removed
        if "SREM" in script:
            token_key, prefix, token = keys_and_args
            assert numkeys == 1
            username = self.values.pop(token_key, None)
            self.ttls.pop(token_key, None)
            if username is None:
                return 0
            user_key = f"{prefix}{username}"
            members = self.sets.get(user_key)
            if members is not None:
                members.discard(token)
                if not members:
                    self.sets.pop(user_key, None)
            return 1
        raise AssertionError("unexpected Lua script")


class BrokenRedis:
    """Redis fake returning unexpected script/count responses."""

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> object:
        del script, numkeys, keys_and_args
        return "unexpected"

    async def scard(self, key: str) -> object:
        del key
        return "unexpected"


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
    assert fake_redis.sets == {"session:user:alice": {"fixed-token"}}
    assert fake_redis.ttls == {"session:fixed-token": 120, "session:user:alice": 120}
    assert fake_redis.calls[0][0] == "eval"
    assert fake_redis.calls[0][3] == (
        "session:fixed-token",
        "session:user:alice",
        "alice",
        "120",
        "fixed-token",
    )

    assert await store.get(token) == Session(username="alice")

    assert await store.revoke(token) is True
    assert fake_redis.values == {}
    assert fake_redis.sets == {}
    assert await store.get(token) is None
    assert await store.revoke(token) is False


async def test_default_ttl_is_used(fake_redis: FakeRedis) -> None:
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    token = await store.create("alice")
    assert fake_redis.ttls[f"session:{token}"] == DEFAULT_SESSION_TTL_SECONDS
    assert fake_redis.ttls["session:user:alice"] == DEFAULT_SESSION_TTL_SECONDS


async def test_get_decodes_bytes_username(fake_redis: FakeRedis) -> None:
    fake_redis.values["session:bytes-token"] = b"alice"
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    assert await store.get("bytes-token") == Session(username="alice")


async def test_empty_token_and_username_skip_redis(fake_redis: FakeRedis) -> None:
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    assert await store.get("") is None
    assert await store.revoke("") is False
    assert await store.revoke_user_sessions("") == 0
    assert await store.count_user_sessions("") == 0
    assert fake_redis.calls == []


async def test_count_user_sessions_reads_index_cardinality(
    fake_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = iter(["one", "two"])
    monkeypatch.setattr(
        "duco_server.gateway.sessions.secrets.token_urlsafe",
        lambda size: next(tokens),
    )
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    await store.create("alice")
    await store.create("alice")

    assert await store.count_user_sessions("alice") == 2
    assert await store.count_user_sessions("bob") == 0
    assert ("scard", "session:user:alice") in fake_redis.calls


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


async def test_revoke_user_sessions_removes_only_indexed_tokens(
    fake_redis: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = iter(["alice-1", "alice-2", "bob-1"])
    monkeypatch.setattr(
        "duco_server.gateway.sessions.secrets.token_urlsafe",
        lambda size: next(tokens),
    )
    store = SessionStore(fake_redis)  # type: ignore[arg-type]
    alice_one = await store.create("alice")
    alice_two = await store.create("alice")
    bob = await store.create("bob")

    assert await store.revoke_user_sessions("alice") == 2
    assert await store.get(alice_one) is None
    assert await store.get(alice_two) is None
    assert await store.get(bob) == Session(username="bob")
    assert "session:user:alice" not in fake_redis.sets
    assert await store.revoke_user_sessions("alice") == 0


async def test_unexpected_script_responses_raise() -> None:
    store = SessionStore(BrokenRedis())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="create"):
        await store.create("alice")
    with pytest.raises(RuntimeError, match="revoke"):
        await store.revoke("token")
    with pytest.raises(RuntimeError, match="user session revoke"):
        await store.revoke_user_sessions("alice")
    with pytest.raises(RuntimeError, match="session count"):
        await store.count_user_sessions("alice")
