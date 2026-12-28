"""Tests for the price history repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from duco_server.infra.db import Database
from duco_server.infra.repos.prices import PriceRepository


class FakeTransaction:
    """Async context manager tracking transaction lifecycle."""

    def __init__(self) -> None:
        self.entered = False

    async def __aenter__(self) -> FakeTransaction:
        self.entered = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback


class FakeConnection:
    """Fake asyncpg connection recording execute calls."""

    def __init__(self) -> None:
        self.execute_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.transactions: list[FakeTransaction] = []

    def transaction(self) -> FakeTransaction:
        transaction = FakeTransaction()
        self.transactions.append(transaction)
        return transaction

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


def _repository() -> tuple[PriceRepository, FakeConnection, FakePool]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return PriceRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


async def test_upsert_prices_writes_all_assets_in_one_transaction() -> None:
    repository, connection, pool = _repository()
    day = date(2026, 12, 28)

    await repository.upsert_prices(
        {"xmg": Decimal("0.01"), "bch": Decimal("0.02")},
        day=day,
        day_unix=1798416000,
    )

    assert pool.acquire_count == 1
    assert len(connection.transactions) == 1
    assert connection.transactions[0].entered is True
    assert len(connection.execute_calls) == 2
    query, args = connection.execute_calls[0]
    assert query == (
        "INSERT INTO price_history (asset, day, day_unix, price) "
        "VALUES ($1, $2, $3, $4) "
        "ON CONFLICT (asset, day) DO UPDATE "
        "SET day_unix = EXCLUDED.day_unix, price = EXCLUDED.price"
    )
    assert args == ("xmg", day, 1798416000, Decimal("0.01"))
    assert connection.execute_calls[1][1] == ("bch", day, 1798416000, Decimal("0.02"))


async def test_upsert_prices_skips_empty_mapping() -> None:
    repository, connection, pool = _repository()

    await repository.upsert_prices({}, day=date(2026, 12, 28), day_unix=0)

    assert pool.acquire_count == 0
    assert connection.execute_calls == []


@pytest.mark.parametrize(
    ("prices", "day_unix", "match"),
    [
        ({"": Decimal("1")}, 0, "asset"),
        ({"bad\nasset": Decimal("1")}, 0, "asset"),
        ({"xmg": Decimal("-1")}, 0, "price"),
        ({"xmg": Decimal("NaN")}, 0, "price"),
        ({"xmg": Decimal("1")}, -1, "day_unix"),
    ],
)
async def test_upsert_prices_validates_inputs_before_opening_transaction(
    prices: dict[str, Decimal],
    day_unix: int,
    match: str,
) -> None:
    repository, connection, pool = _repository()

    with pytest.raises(ValueError, match=match):
        await repository.upsert_prices(
            prices,
            day=date(2026, 12, 28),
            day_unix=day_unix,
        )
    assert pool.acquire_count == 0
    assert connection.transactions == []
