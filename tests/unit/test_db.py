"""Tests for the asyncpg database wrapper."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from duco_server.infra.db import Database


class FakeTransaction:
    """Async context manager returned by a fake connection."""

    async def __aenter__(self) -> "FakeTransaction":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeConnection:
    """Fake asyncpg connection supporting transaction blocks."""

    def __init__(self) -> None:
        self.transactions = 0

    def transaction(self) -> FakeTransaction:
        self.transactions += 1
        return FakeTransaction()


class FakePool:
    """Fake asyncpg pool supporting acquire and close."""

    def __init__(self) -> None:
        self.connection = FakeConnection()
        self.closed = False
        self.acquire_count = 0

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakeConnection]:
        self.acquire_count += 1
        yield self.connection

    async def close(self) -> None:
        self.closed = True


async def test_connect_creates_pool(monkeypatch: Any) -> None:
    fake_pool = FakePool()
    captured: dict[str, Any] = {}

    async def fake_create_pool(**kwargs: Any) -> FakePool:
        captured.update(kwargs)
        return fake_pool

    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)
    database = await Database.connect(
        "postgresql://duco:duco@localhost:5432/duco",
        min_size=2,
        max_size=4,
        command_timeout=5.0,
    )
    assert captured == {
        "dsn": "postgresql://duco:duco@localhost:5432/duco",
        "min_size": 2,
        "max_size": 4,
        "command_timeout": 5.0,
    }
    await database.close()
    assert fake_pool.closed


async def test_acquire_and_transaction() -> None:
    fake_pool = FakePool()
    database = Database(fake_pool)  # type: ignore[arg-type]
    async with database.acquire() as connection:
        assert connection is fake_pool.connection
    async with database.transaction() as connection:
        assert connection is fake_pool.connection
    assert fake_pool.acquire_count == 2
    assert fake_pool.connection.transactions == 1
