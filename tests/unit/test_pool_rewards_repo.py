"""Tests for idempotent pool reward crediting in the transactions repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest

from duco_server.domain.pools import PoolRewardBatch, PoolRewardEntry
from duco_server.infra.db import Database
from duco_server.infra.repos.transactions import TransactionRepository


@dataclass
class FakeTransaction:
    entered: bool = False

    async def __aenter__(self) -> FakeTransaction:
        self.entered = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback


@dataclass
class FakeConnection:
    fetchval_results: list[Any] = field(default_factory=list)
    calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    transactions: list[FakeTransaction] = field(default_factory=list)

    def transaction(self) -> FakeTransaction:
        transaction = FakeTransaction()
        self.transactions.append(transaction)
        return transaction

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.calls.append((query, args))
        if not self.fetchval_results:
            raise AssertionError("unexpected fetchval")
        return self.fetchval_results.pop(0)

    async def execute(self, query: str, *args: Any) -> str:
        del query, args
        return "OK"


class FakePool:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakeConnection]:
        yield self.connection

    @asynccontextmanager
    async def transaction_scope(self) -> AsyncIterator[FakeConnection]:
        yield self.connection


def _repository(
    results: list[Any],
) -> tuple[TransactionRepository, FakeConnection, FakePool]:
    connection = FakeConnection(fetchval_results=results)
    pool = FakePool(connection)

    @asynccontextmanager
    async def transaction() -> AsyncIterator[FakeConnection]:
        yield connection

    pool.transaction = transaction  # type: ignore[method-assign]
    return TransactionRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


def _batch() -> PoolRewardBatch:
    return PoolRewardBatch(
        batch_id="batch-1",
        entries=(
            PoolRewardEntry(entry_id="e1", username="alice", amount=Decimal("1.5")),
            PoolRewardEntry(entry_id="e2", username="bob", amount=Decimal("2.25")),
        ),
    )


async def test_credit_pool_rewards_inserts_transaction_then_updates_balance() -> None:
    repository, connection, pool = _repository([True, 0, 101, "alice", 102, "bob"])

    result = await repository.credit_pool_rewards(
        pool_id="pool-1",
        pool_name="Pool One",
        batch=_batch(),
    )

    assert (result.credited, result.skipped) == (2, 0)
    assert pool.connection is connection
    del pool
    assert len(connection.calls) == 6
    insert_query, insert_args = connection.calls[2]
    assert "INSERT INTO transactions" in insert_query
    assert "SELECT $1, $2, 'reward', $3, $4, $5" in insert_query
    assert "WHERE EXISTS (SELECT 1 FROM users WHERE username = $1)" in insert_query
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in insert_query
    assert insert_args == (
        "alice",
        Decimal("1.5"),
        "pool reward Pool One batch batch-1",
        "pool-1:batch-1:e1",
        "pool-1",
    )
    update_query, update_args = connection.calls[3]
    assert "UPDATE users" in update_query
    assert "balance = balance + $2" in update_query
    assert "version = version + 1" in update_query
    assert update_args == ("alice", Decimal("1.5"))
    assert connection.calls[4][1][3] == "pool-1:batch-1:e2"


async def test_credit_pool_rewards_skips_duplicate_or_missing_user_entries() -> None:
    repository, connection, _ = _repository([True, 0, None, 102, "bob"])

    result = await repository.credit_pool_rewards(
        pool_id="pool-1",
        pool_name="Pool One",
        batch=_batch(),
    )

    assert (result.credited, result.skipped) == (1, 1)
    assert len(connection.calls) == 5
    assert "INSERT INTO transactions" in connection.calls[2][0]
    assert "INSERT INTO transactions" in connection.calls[3][0]
    assert "UPDATE users" in connection.calls[4][0]


async def test_credit_pool_rewards_enforces_enabled_pool_and_daily_cap() -> None:
    from duco_server.domain.pools import PoolDisabledError, PoolRewardCapError

    disabled_repository, _, _ = _repository([False])
    with pytest.raises(PoolDisabledError):
        await disabled_repository.credit_pool_rewards(
            pool_id="pool-1",
            pool_name="Pool One",
            batch=_batch(),
        )

    capped_repository, _, _ = _repository([True, Decimal("100000")])
    with pytest.raises(PoolRewardCapError):
        await capped_repository.credit_pool_rewards(
            pool_id="pool-1",
            pool_name="Pool One",
            batch=_batch(),
        )


async def test_credit_pool_rewards_raises_if_user_disappears_after_insert() -> None:
    repository, _, _ = _repository([True, 0, 101, None])

    with pytest.raises(RuntimeError, match="disappeared"):
        await repository.credit_pool_rewards(
            pool_id="pool-1",
            pool_name="Pool One",
            batch=_batch(),
        )
