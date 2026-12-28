"""Tests for the BALA balance handler and Redis balance cache."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest

from duco_server.gateway.balance_cache import BalanceCache, format_balance
from duco_server.gateway.handlers.balance import (
    BALANCE_NOT_LOGGED_IN_RESPONSE,
    BALANCE_UNKNOWN_USER_RESPONSE,
    BalanceHandler,
    BalanceResult,
    BalanceStatus,
)
from duco_server.gateway.protocol import BalanceCommand
from duco_server.gateway.sessions import Session


@dataclass
class FakeRedis:
    """Minimal async Redis fake for balance cache tests."""

    values: dict[str, str | bytes] = field(default_factory=dict)
    ttls: dict[str, int | None] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)

    async def get(self, key: str) -> str | bytes | None:
        self.calls.append(("get", key))
        return self.values.get(key)

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        self.calls.append(("set", key, value, ex))
        self.values[key] = value
        self.ttls[key] = ex
        return True

    async def delete(self, key: str) -> int:
        self.calls.append(("delete", key))
        return 1 if self.values.pop(key, None) is not None else 0


@dataclass
class FakeSessions:
    """Session store fake mapping tokens to usernames."""

    tokens: dict[str, str] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    async def get(self, token: str) -> Session | None:
        self.calls.append(token)
        username = self.tokens.get(token)
        return Session(username=username) if username is not None else None


@dataclass
class FakeUsers:
    """User repository fake with balances and recorded lookups."""

    balances: dict[str, Decimal | None] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    async def get_balance(self, username: str) -> Decimal | None:
        self.calls.append(username)
        return self.balances.get(username)


def _handler(
    *,
    redis: FakeRedis | None = None,
    sessions: FakeSessions | None = None,
    users: FakeUsers | None = None,
) -> tuple[BalanceHandler, FakeRedis, FakeSessions, FakeUsers]:
    redis_store = redis or FakeRedis()
    session_store = sessions or FakeSessions(tokens={"token-alice": "alice"})
    user_repo = users or FakeUsers(balances={"alice": Decimal("12.5000000000")})
    cache = BalanceCache(redis_store)  # type: ignore[arg-type]
    handler = BalanceHandler(
        sessions=session_store,  # type: ignore[arg-type]
        users=user_repo,  # type: ignore[arg-type]
        cache=cache,
    )
    return handler, redis_store, session_store, user_repo


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.0000000000"), "0"),
        (Decimal("12.5000000000"), "12.5"),
        (Decimal("100.0000000000"), "100"),
        (Decimal("123.4567890123"), "123.4567890123"),
    ],
)
def test_format_balance(value: Decimal, expected: str) -> None:
    assert format_balance(value) == expected


def test_balance_cache_validates_ttl() -> None:
    with pytest.raises(ValueError, match="TTL"):
        BalanceCache(FakeRedis(), ttl_seconds=0)  # type: ignore[arg-type]


async def test_balance_cache_decodes_bytes_and_invalidates_malformed() -> None:
    redis = FakeRedis(values={"balance:alice": b"10.2500000000"})
    cache = BalanceCache(redis, ttl_seconds=7)  # type: ignore[arg-type]

    assert await cache.get("alice") == Decimal("10.2500000000")
    await cache.set("alice", Decimal("10.2500000000"))
    assert redis.values["balance:alice"] == "10.25"
    assert redis.ttls["balance:alice"] == 7
    await cache.invalidate("alice")
    assert "balance:alice" not in redis.values
    assert redis.calls[-1] == ("delete", "balance:alice")

    redis.values["balance:bob"] = "not-a-number"
    assert await cache.get("bob") is None
    assert "balance:bob" not in redis.values


async def test_balance_requires_valid_session() -> None:
    handler, redis, sessions, users = _handler()

    result = await handler.handle_balance(BalanceCommand(), session_token=None)

    assert result == BalanceResult(
        status=BalanceStatus.NOT_LOGGED_IN,
        response=BALANCE_NOT_LOGGED_IN_RESPONSE,
    )
    assert bool(result) is False
    assert sessions.calls == [""]
    assert redis.calls == []
    assert users.calls == []

    invalid = await handler.handle_balance(
        BalanceCommand(),
        session_token="unknown-token",
    )
    assert invalid.status is BalanceStatus.NOT_LOGGED_IN
    assert invalid.balance is None
    assert users.calls == []


async def test_balance_uses_redis_cache_when_present() -> None:
    redis = FakeRedis(values={"balance:alice": "12.5"})
    handler, _, _, users = _handler(redis=redis)

    result = await handler.handle_balance(BalanceCommand(), session_token="token-alice")

    assert result == BalanceResult(
        status=BalanceStatus.OK,
        response="12.5",
        balance=Decimal("12.5"),
    )
    assert bool(result) is True
    assert users.calls == []
    assert redis.calls == [("get", "balance:alice")]


async def test_balance_loads_from_repository_and_caches_on_miss() -> None:
    handler, redis, _, users = _handler()

    result = await handler.handle_balance(BalanceCommand(), session_token="token-alice")

    assert result.status is BalanceStatus.OK
    assert result.response == "12.5"
    assert result.balance == Decimal("12.5")
    assert users.calls == ["alice"]
    assert redis.values == {"balance:alice": "12.5"}
    assert redis.ttls == {"balance:alice": 5}
    assert redis.calls == [
        ("get", "balance:alice"),
        ("set", "balance:alice", "12.5", 5),
    ]


async def test_balance_reloads_after_malformed_cache_entry() -> None:
    redis = FakeRedis(values={"balance:alice": "broken"})
    handler, _, _, users = _handler(redis=redis)

    result = await handler.handle_balance(BalanceCommand(), session_token="token-alice")

    assert result.status is BalanceStatus.OK
    assert result.balance == Decimal("12.5")
    assert users.calls == ["alice"]
    assert redis.values == {"balance:alice": "12.5"}
    assert ("delete", "balance:alice") in redis.calls


async def test_balance_unknown_user_is_not_cached() -> None:
    users = FakeUsers(balances={"alice": None})
    handler, redis, _, _ = _handler(users=users)

    result = await handler.handle_balance(BalanceCommand(), session_token="token-alice")

    assert result == BalanceResult(
        status=BalanceStatus.UNKNOWN_USER,
        response=BALANCE_UNKNOWN_USER_RESPONSE,
    )
    assert redis.values == {}


async def test_balance_explicit_username_reads_that_account() -> None:
    users = FakeUsers(balances={"bob": Decimal("99.0000000000")})
    handler, _, _, _ = _handler(users=users)

    result = await handler.handle_balance(
        BalanceCommand(username="bob"),
        session_token="token-alice",
    )

    assert result.status is BalanceStatus.OK
    assert result.response == "99"
    assert users.calls == ["bob"]
