"""Tests for the miner sessions repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from typing import Any
from uuid import UUID

import pytest

from duco_server.domain.mining import MinerHeartbeat
from duco_server.infra.db import Database
from duco_server.infra.repos.miner_sessions import MinerSessionRepository


class FakeConnection:
    """Fake asyncpg connection recording execute/fetch calls."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.execute_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fetch_calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, query: str, *args: Any) -> str:
        self.execute_calls.append((query, args))
        return "INSERT 0 1"

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.fetch_calls.append((query, args))
        return self.rows


class FakePool:
    """Fake asyncpg pool exposing one connection."""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.acquire_count = 0

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakeConnection]:
        self.acquire_count += 1
        yield self.connection


def _repository() -> tuple[MinerSessionRepository, FakeConnection, FakePool]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return MinerSessionRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


async def test_upsert_session_inserts_parameterized_row() -> None:
    repository, connection, pool = _repository()
    heartbeat = MinerHeartbeat(
        thread_id="thread-1",
        username="alice",
        hashrate=123.5,
        sharetime=0.25,
        accepted=4,
        rejected=1,
        diff=32,
        software="duco-miner 3.0",
        identifier="rig-1",
        algorithm="duco-s1",
        pool="pool-1",
        walletid="wallet-1",
        threads=2,
        kolkaid=7,
        ping=15,
        iot="none",
        sharerate=8,
        ip="127.0.0.1",
    )
    last_seen = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    expires_at = last_seen + timedelta(seconds=120)

    await repository.upsert_session(
        heartbeat,
        last_seen=last_seen,
        expires_at=expires_at,
    )

    assert pool.acquire_count == 1
    assert len(connection.execute_calls) == 1
    query, args = connection.execute_calls[0]
    assert query.startswith("INSERT INTO miner_sessions (")
    assert "ON CONFLICT (threadid) DO UPDATE SET" in query
    placeholders = ", ".join(f"${index}" for index in range(1, 23))
    assert placeholders in query
    assert "WHERE miner_sessions.pool_id IS NOT DISTINCT FROM EXCLUDED.pool_id" in query
    assert isinstance(args[0], UUID)
    assert args[1:] == (
        "thread-1",
        "alice",
        123.5,
        0.25,
        4,
        1,
        32,
        "duco-miner 3.0",
        "rig-1",
        "duco-s1",
        "pool-1",
        "wallet-1",
        2,
        7,
        15,
        "none",
        8,
        IPv4Address("127.0.0.1"),
        last_seen,
        expires_at,
        None,
    )


async def test_upsert_session_rejects_invalid_timestamps_before_query() -> None:
    repository, connection, pool = _repository()
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice")
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="timezone-aware"):
        await repository.upsert_session(
            heartbeat,
            last_seen=datetime(2026, 12, 29, 12, 0),
            expires_at=now,
        )

    with pytest.raises(ValueError, match="after last_seen"):
        await repository.upsert_session(
            heartbeat,
            last_seen=now,
            expires_at=now,
        )

    assert pool.acquire_count == 0
    assert connection.execute_calls == []


async def test_delete_expired_returns_removed_thread_ids() -> None:
    repository, connection, pool = _repository()
    connection.rows = [{"threadid": "thread-1"}, {"threadid": "thread-2"}]
    now = datetime(2026, 12, 29, 12, 5, tzinfo=UTC)

    removed = await repository.delete_expired(now=now)

    assert removed == ("thread-1", "thread-2")
    assert pool.acquire_count == 1
    assert connection.fetch_calls == [
        ("DELETE FROM miner_sessions WHERE expires_at <= $1 RETURNING threadid", (now,))
    ]


async def test_delete_expired_rejects_naive_clock_before_query() -> None:
    repository, connection, pool = _repository()

    with pytest.raises(ValueError, match="timezone-aware"):
        await repository.delete_expired(now=datetime(2026, 12, 29, 12, 5))

    assert pool.acquire_count == 0
    assert connection.fetch_calls == []
