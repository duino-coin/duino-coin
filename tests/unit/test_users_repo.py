"""Tests for the users authentication repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest

from duco_server.infra.db import Database
from duco_server.infra.repos.users import (
    CreateUserOutcome,
    UserAdminRecord,
    UserAuthRecord,
    UserRepository,
)


class FakeTransaction:
    """Async context manager tracking transaction lifecycle."""

    def __init__(self) -> None:
        self.entered = False
        self.exited_with: list[tuple[object, object, object]] = []

    async def __aenter__(self) -> FakeTransaction:
        self.entered = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.exited_with.append((exc_type, exc, traceback))


class FakeConnection:
    """Fake asyncpg connection for user repository tests."""

    def __init__(self) -> None:
        self.row: dict[str, Any] | None = None
        self.fetchval_result: Any = None
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.execute_calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.transactions: list[FakeTransaction] = []

    def transaction(self) -> FakeTransaction:
        transaction = FakeTransaction()
        self.transactions.append(transaction)
        return transaction

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append(("fetchrow", query, args))
        return self.row

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.calls.append(("fetchval", query, args))
        return self.fetchval_result

    async def execute(self, query: str, *args: Any) -> str:
        self.execute_calls.append(("execute", query, args))
        return "OK"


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


async def test_get_admin_record_maps_columns_without_credentials() -> None:
    repository, connection, pool = _repository()
    connection.row = {
        "username": "alice",
        "balance": Decimal("12.5000000000"),
        "ban": 1,
        "ban_reason": "multi-account",
        "version": 4,
    }

    record = await repository.get_admin_record("alice")

    assert record == UserAdminRecord(
        username="alice",
        balance=Decimal("12.5"),
        ban=1,
        ban_reason="multi-account",
        version=4,
    )
    assert pool.acquire_count == 1
    kind, query, args = connection.calls[0]
    assert kind == "fetchrow"
    assert query == (
        "SELECT username, balance, ban, ban_reason, version FROM users WHERE username = $1"
    )
    assert args == ("alice",)


async def test_get_admin_record_returns_none_for_missing_user() -> None:
    repository, _, _ = _repository()
    assert await repository.get_admin_record("missing") is None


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


async def test_create_user_inserts_parameterized_row() -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = "alice"

    outcome = await repository.create_user(
        username="alice",
        password_hash="$argon2id$hash",
        email="alice@example.com",
    )

    assert outcome is CreateUserOutcome.CREATED
    assert pool.acquire_count == 1
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert query == (
        "INSERT INTO users (username, password_hash, email) "
        "VALUES ($1, $2, $3) "
        "ON CONFLICT DO NOTHING "
        "RETURNING username"
    )
    assert args == ("alice", "$argon2id$hash", "alice@example.com")


async def test_create_user_classifies_username_conflict() -> None:
    repository, connection, _ = _repository()
    connection.row = {"username_taken": True, "email_taken": True}

    outcome = await repository.create_user(
        username="alice",
        password_hash="$argon2id$hash",
        email="alice@example.com",
    )

    assert outcome is CreateUserOutcome.USERNAME_TAKEN
    assert len(connection.calls) == 2
    kind, query, args = connection.calls[1]
    assert kind == "fetchrow"
    assert query == (
        "SELECT "
        "EXISTS(SELECT 1 FROM users WHERE username = $1) AS username_taken, "
        "EXISTS(SELECT 1 FROM users WHERE email = $2) AS email_taken"
    )
    assert args == ("alice", "alice@example.com")


async def test_create_user_classifies_email_conflict() -> None:
    repository, connection, _ = _repository()
    connection.row = {"username_taken": False, "email_taken": True}

    outcome = await repository.create_user(
        username="bob",
        password_hash="$argon2id$hash",
        email="alice@example.com",
    )

    assert outcome is CreateUserOutcome.EMAIL_TAKEN


async def test_create_user_raises_when_conflict_is_unclassified() -> None:
    repository, connection, _ = _repository()
    connection.row = {"username_taken": False, "email_taken": False}

    with pytest.raises(RuntimeError, match="classified"):
        await repository.create_user(
            username="bob",
            password_hash="$argon2id$hash",
            email="bob@example.com",
        )


async def test_create_user_raises_when_conflict_query_returns_no_row() -> None:
    repository, _, _ = _repository()

    with pytest.raises(RuntimeError, match="no row"):
        await repository.create_user(
            username="bob",
            password_hash="$argon2id$hash",
            email="bob@example.com",
        )


async def test_set_ban_updates_user_and_writes_audit_log_in_transaction() -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = "alice"

    updated = await repository.set_ban(
        "alice",
        banned=True,
        reason="  multi-account  ",
        actor="  admin  ",
    )

    assert updated is True
    assert pool.acquire_count == 1
    assert len(connection.transactions) == 1
    assert connection.transactions[0].entered is True
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert query == (
        "UPDATE users "
        "SET ban = $1, ban_reason = $2, version = version + 1 "
        "WHERE username = $3 "
        "RETURNING username"
    )
    assert args == (1, "multi-account", "alice")
    execute_kind, audit_query, audit_args = connection.execute_calls[0]
    assert execute_kind == "execute"
    assert audit_query == (
        "INSERT INTO audit_log (actor, action, target, details) VALUES ($1, $2, $3, $4::jsonb)"
    )
    assert audit_args[:3] == ("admin", "ban", "alice")
    assert audit_args[3] == '{"ban": 1, "reason": "multi-account"}'


async def test_unban_clears_reason_and_writes_audit_log() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = "alice"

    updated = await repository.set_ban(
        "alice",
        banned=False,
        reason="ignored",
        actor="admin",
    )

    assert updated is True
    assert connection.calls[0][2] == (0, "None", "alice")
    _, _, audit_args = connection.execute_calls[0]
    assert audit_args[:3] == ("admin", "unban", "alice")
    assert audit_args[3] == '{"ban": 0, "reason": "None"}'


async def test_set_ban_does_not_write_audit_log_for_unknown_user() -> None:
    repository, connection, _ = _repository()

    updated = await repository.set_ban(
        "missing",
        banned=True,
        reason="abuse",
        actor="admin",
    )

    assert updated is False
    assert connection.execute_calls == []


@pytest.mark.parametrize(
    ("banned", "reason", "actor", "match"),
    [
        (True, "  ", "admin", "reason"),
        (True, "line\nbreak", "admin", "single line"),
        (False, "None", "  ", "actor"),
        (False, "None", "bad\tactor", "single line"),
    ],
)
async def test_set_ban_validates_reason_and_actor(
    banned: bool,
    reason: str,
    actor: str,
    match: str,
) -> None:
    repository, connection, pool = _repository()

    with pytest.raises(ValueError, match=match):
        await repository.set_ban(
            "alice",
            banned=banned,
            reason=reason,
            actor=actor,
        )
    assert pool.acquire_count == 0
    assert connection.transactions == []
