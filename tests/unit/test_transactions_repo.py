"""Tests for the atomic transactions repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from ipaddress import IPv6Address, ip_address
from typing import Any

import pytest

import duco_server.infra.repos.transactions as transactions_module
from duco_server.infra.db import Database
from duco_server.infra.repos.transactions import (
    TransactionRecord,
    TransactionRepository,
    TransferOutcome,
    TransferOutcomeStatus,
)


class FakeTransaction:
    """Async context manager tracking transaction exit values."""

    def __init__(self) -> None:
        self.entered = False
        self.exited_with: list[tuple[object, object, object]] = []

    async def __aenter__(self) -> FakeTransaction:
        self.entered = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.exited_with.append((exc_type, exc, traceback))


@dataclass
class FakeConnection:
    """Fake asyncpg connection recording fetch and execute calls."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    fetch_calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    execute_calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    transactions: list[FakeTransaction] = field(default_factory=list)

    def transaction(self) -> FakeTransaction:
        transaction = FakeTransaction()
        self.transactions.append(transaction)
        return transaction

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.fetch_calls.append((query, args))
        return self.rows

    async def execute(self, query: str, *args: Any) -> str:
        self.execute_calls.append((query, args))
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


def _repository() -> tuple[TransactionRepository, FakeConnection, FakePool]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return TransactionRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


async def test_transfer_locks_accounts_updates_balances_and_records_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, connection, pool = _repository()
    connection.rows = [
        {"username": "alice", "balance": Decimal("3.5000000000")},
        {"username": "bob", "balance": Decimal("1.0000000000")},
    ]
    seen_digest_sizes: list[int] = []

    def fake_token_hex(size: int) -> str:
        seen_digest_sizes.append(size)
        return "ab" * 20

    monkeypatch.setattr(transactions_module, "token_hex", fake_token_hex)
    peer_ip = ip_address("2001:db8::1")

    outcome = await repository.transfer(
        sender="alice",
        recipient="bob",
        amount=Decimal("3.5"),
        memo="thanks",
        ip_addr=peer_ip,
    )

    assert outcome == TransferOutcome(
        status=TransferOutcomeStatus.COMPLETED,
        tx_hash="ab" * 20,
    )
    assert bool(outcome) is True
    assert seen_digest_sizes == [20]
    assert pool.acquire_count == 1
    assert len(connection.transactions) == 1

    fetch_query, fetch_args = connection.fetch_calls[0]
    assert fetch_query == (
        "SELECT username, balance, ban FROM users "
        "WHERE username = ANY($1::text[]) "
        "ORDER BY username FOR UPDATE"
    )
    assert fetch_args == (["alice", "bob"],)

    assert len(connection.execute_calls) == 2
    update_query, update_args = connection.execute_calls[0]
    assert update_query == (
        "UPDATE users "
        "SET balance = CASE WHEN username = $1 THEN balance - $2 "
        "ELSE balance + $2 END, "
        "version = version + 1 "
        "WHERE username IN ($1, $3)"
    )
    assert update_args == ("alice", Decimal("3.5"), "bob")

    insert_query, insert_args = connection.execute_calls[1]
    assert insert_query == (
        "INSERT INTO transactions "
        "(username, delta, kind, recipient, memo, tx_hash, ip_addr) "
        "VALUES ($1, $2, 'transfer', $3, $4, $5, $6)"
    )
    assert insert_args == (
        "alice",
        Decimal("-3.5"),
        "bob",
        "thanks",
        "ab" * 20,
        peer_ip,
    )
    assert isinstance(insert_args[5], IPv6Address)


async def test_transfer_locks_usernames_in_sorted_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, connection, _ = _repository()
    connection.rows = [
        {"username": "alice", "balance": Decimal("10")},
        {"username": "zoe", "balance": Decimal("1")},
    ]
    monkeypatch.setattr(transactions_module, "token_hex", lambda _: "cd" * 20)

    outcome = await repository.transfer(
        sender="zoe",
        recipient="alice",
        amount=Decimal("1"),
        memo="back",
    )

    assert outcome.status is TransferOutcomeStatus.COMPLETED
    assert connection.fetch_calls[0][1] == (["alice", "zoe"],)
    assert connection.execute_calls[1][1][-1] is None


@pytest.mark.parametrize(
    ("rows", "expected_status"),
    [
        (
            [{"username": "bob", "balance": Decimal("1")}],
            TransferOutcomeStatus.SENDER_NOT_FOUND,
        ),
        (
            [{"username": "alice", "balance": Decimal("10")}],
            TransferOutcomeStatus.RECIPIENT_NOT_FOUND,
        ),
        (
            [
                {"username": "alice", "balance": Decimal("2.4999999999")},
                {"username": "bob", "balance": Decimal("1")},
            ],
            TransferOutcomeStatus.INSUFFICIENT_FUNDS,
        ),
    ],
)
async def test_transfer_returns_failure_without_writing(
    rows: list[dict[str, Any]],
    expected_status: TransferOutcomeStatus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, connection, _ = _repository()
    connection.rows = rows
    monkeypatch.setattr(transactions_module, "token_hex", lambda _: "ef" * 20)

    outcome = await repository.transfer(
        sender="alice",
        recipient="bob",
        amount=Decimal("2.5"),
        memo="test",
    )

    assert outcome == TransferOutcome(status=expected_status)
    assert bool(outcome) is False
    assert connection.execute_calls == []
    assert len(connection.transactions) == 1


async def test_transfer_rejects_self_transfer_before_touching_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, connection, pool = _repository()
    monkeypatch.setattr(transactions_module, "token_hex", lambda _: "00" * 20)

    outcome = await repository.transfer(
        sender="alice",
        recipient="alice",
        amount=Decimal("1"),
        memo="test",
    )

    assert outcome == TransferOutcome(status=TransferOutcomeStatus.SELF_TRANSFER)
    assert pool.acquire_count == 0
    assert connection.fetch_calls == []
    assert connection.execute_calls == []


async def test_transfer_rejects_banned_sender_without_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, connection, _ = _repository()
    connection.rows = [
        {"username": "alice", "balance": Decimal("10"), "ban": 1},
        {"username": "bob", "balance": Decimal("1"), "ban": 0},
    ]
    monkeypatch.setattr(transactions_module, "token_hex", lambda _: "ef" * 20)

    outcome = await repository.transfer(
        sender="alice",
        recipient="bob",
        amount=Decimal("1"),
        memo="test",
    )

    assert outcome == TransferOutcome(status=TransferOutcomeStatus.BANNED)
    assert connection.execute_calls == []


@pytest.mark.parametrize("amount", [Decimal("0"), Decimal("-1"), Decimal("NaN")])
async def test_transfer_rejects_non_positive_or_non_finite_amount(amount: Decimal) -> None:
    repository, _, pool = _repository()

    with pytest.raises(ValueError, match="finite and positive"):
        await repository.transfer(
            sender="alice",
            recipient="bob",
            amount=amount,
            memo="test",
        )
    assert pool.acquire_count == 0


async def test_get_recent_for_user_maps_rows_and_uses_parameterized_query() -> None:
    repository, connection, pool = _repository()
    timestamp = datetime(2026, 12, 28, 10, 30, 0, tzinfo=UTC)
    connection.rows = [
        {
            "ts": timestamp,
            "username": "alice",
            "delta": Decimal("-12.5000000000"),
            "recipient": "bob",
            "memo": "thanks",
            "tx_hash": "abc123",
        },
        {
            "ts": timestamp,
            "username": "Duino-Coin Masternode",
            "delta": Decimal("5.0000000000"),
            "recipient": None,
            "memo": None,
            "tx_hash": None,
        },
    ]

    records = await repository.get_recent_for_user("alice", 5)

    assert records == (
        TransactionRecord(
            ts=timestamp,
            username="alice",
            delta=Decimal("-12.5"),
            recipient="bob",
            memo="thanks",
            tx_hash="abc123",
        ),
        TransactionRecord(
            ts=timestamp,
            username="Duino-Coin Masternode",
            delta=Decimal("5"),
            recipient=None,
            memo=None,
            tx_hash=None,
        ),
    )
    assert pool.acquire_count == 1
    query, args = connection.fetch_calls[0]
    assert query == (
        "SELECT ts, username, delta, recipient, memo, tx_hash "
        "FROM transactions "
        "WHERE username = $1 OR recipient = $1 "
        "ORDER BY id DESC LIMIT $2"
    )
    assert args == ("alice", 5)


async def test_get_recent_for_user_rejects_non_positive_limit() -> None:
    repository, _, pool = _repository()

    with pytest.raises(ValueError, match="limit"):
        await repository.get_recent_for_user("alice", 0)
    assert pool.acquire_count == 0


async def test_transfer_error_propagates_out_of_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, connection, _ = _repository()
    connection.rows = [
        {"username": "alice", "balance": Decimal("10")},
        {"username": "bob", "balance": Decimal("1")},
    ]
    monkeypatch.setattr(transactions_module, "token_hex", lambda _: "12" * 20)

    async def failing_fetch(query: str, *args: Any) -> list[dict[str, Any]]:
        del query, args
        raise RuntimeError("database unavailable")

    connection.fetch = failing_fetch  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="database unavailable"):
        await repository.transfer(
            sender="alice",
            recipient="bob",
            amount=Decimal("1"),
            memo="test",
        )
    assert connection.transactions[0].exited_with[0][0] is RuntimeError
