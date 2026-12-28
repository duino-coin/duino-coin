"""Tests for the users authentication repository."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

from duco_server.infra.db import Database
from duco_server.infra.repos.users import UserAuthRecord, UserRepository


class FakeConnection:
    """Fake asyncpg connection for user repository tests."""

    def __init__(self) -> None:
        self.row: dict[str, Any] | None = None
        self.fetchval_result: Any = None
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append(("fetchrow", query, args))
        return self.row

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.calls.append(("fetchval", query, args))
        return self.fetchval_result


class FakePool:
    """Fake asyncpg pool exposing one connection."""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.acquire_count = 0

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakeConnection]:
        self.acquire_count += 1
        yield self.connection


def _repository() -> tuple[UserRepository, FakeConnection, FakePool]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return UserRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


async def test_get_auth_record_maps_columns() -> None:
    repository, connection, pool = _repository()
    connection.row = {"password_hash": "$2b$04$legacy", "ban": 0}

    record = await repository.get_auth_record("alice")

    assert record == UserAuthRecord(password_hash="$2b$04$legacy", ban=0)
    assert "legacy" not in repr(record)
    assert pool.acquire_count == 1
    kind, query, args = connection.calls[0]
    assert kind == "fetchrow"
    assert query == "SELECT password_hash, ban FROM users WHERE username = $1"
    assert args == ("alice",)


async def test_get_auth_record_returns_none_for_missing_user() -> None:
    repository, _, _ = _repository()

    assert await repository.get_auth_record("missing") is None


async def test_replace_password_hash_uses_parameterized_cas_update() -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = "alice"

    updated = await repository.replace_password_hash(
        "alice",
        "$argon2id$new",
        expected_password_hash="$2b$04$legacy",
    )

    assert updated is True
    assert pool.acquire_count == 1
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert "UPDATE users" in query
    assert "password_hash = $1" in query
    assert "version = version + 1" in query
    assert "username = $2 AND password_hash = $3" in query
    assert "RETURNING username" in query
    assert args == ("$argon2id$new", "alice", "$2b$04$legacy")


async def test_replace_password_hash_reports_lost_race() -> None:
    repository, connection, _ = _repository()

    updated = await repository.replace_password_hash(
        "alice",
        "$argon2id$new",
        expected_password_hash="$2b$04$legacy",
    )

    assert updated is False
    assert connection.fetchval_result is None


async def test_user_exists_queries_exists() -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = True

    assert await repository.user_exists("alice") is True
    assert pool.acquire_count == 1
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert query == "SELECT EXISTS(SELECT 1 FROM users WHERE username = $1)"
    assert args == ("alice",)

    connection.fetchval_result = False
    assert await repository.user_exists("missing") is False


async def test_get_balance_returns_numeric_or_none() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = Decimal("12.5000000000")

    assert await repository.get_balance("alice") == Decimal("12.5")
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert query == "SELECT balance FROM users WHERE username = $1"
    assert args == ("alice",)

    connection.fetchval_result = None
    assert await repository.get_balance("missing") is None
