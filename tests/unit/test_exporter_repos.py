"""Tests for repository queries used by the read-model exporter."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from duco_server.infra.db import Database
from duco_server.infra.repos.blocks import BlocksRepository
from duco_server.infra.repos.miner_sessions import MinerSessionRepository
from duco_server.infra.repos.pools import PoolsRepository
from duco_server.infra.repos.prices import PriceRepository
from duco_server.infra.repos.transactions import TransactionRepository
from duco_server.infra.repos.users import UserRepository


class FakeConnection:
    """Fake asyncpg connection returning configured rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.row: dict[str, Any] | None = None
        self.fetch_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fetchrow_calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.fetch_calls.append((query, args))
        return self.rows

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.fetchrow_calls.append((query, args))
        return self.row


class FakePool:
    """Fake asyncpg pool exposing one connection."""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakeConnection]:
        yield self.connection


def _database() -> tuple[Database, FakeConnection]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return Database(pool), connection  # type: ignore[arg-type]


async def test_miner_sessions_list_active_filters_expired_and_maps_rows() -> None:
    database, connection = _database()
    connection.rows = [
        {
            "threadid": "thread-1",
            "username": "alice",
            "hashrate": 10.5,
            "sharetime": None,
            "accepted": 2,
            "rejected": 1,
            "diff": None,
            "software": None,
            "identifier": "rig",
            "algorithm": None,
            "pool": None,
            "walletid": None,
            "threads": 2,
            "kolkaid": None,
            "ping": 0,
            "iot": None,
            "sharerate": None,
        }
    ]
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

    rows = await MinerSessionRepository(database).list_active(now=now)

    assert len(rows) == 1
    assert rows[0].threadid == "thread-1"
    assert rows[0].hashrate == 10.5
    assert rows[0].sharetime is None
    assert rows[0].threads == 2
    query, args = connection.fetch_calls[0]
    assert "FROM miner_sessions WHERE expires_at > $1" in query
    assert args == (now,)


async def test_miner_sessions_list_active_rejects_naive_clock() -> None:
    database, connection = _database()

    with pytest.raises(ValueError, match="timezone-aware"):
        await MinerSessionRepository(database).list_active(now=datetime(2026, 12, 29, 12, 0))

    assert connection.fetch_calls == []


async def test_transactions_list_for_export_maps_legacy_columns() -> None:
    database, connection = _database()
    ts = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    connection.rows = [
        {
            "id": 5,
            "ts": ts,
            "username": "alice",
            "delta": Decimal("-12.5000000000"),
            "recipient": "bob",
            "memo": "rent",
            "tx_hash": "abc",
            "ip_addr": "127.0.0.1",
        }
    ]

    rows = await TransactionRepository(database).list_for_export()

    assert len(rows) == 1
    row = rows[0]
    assert row.id == 5
    assert row.timestamp == int(ts.timestamp())
    assert row.username == "alice"
    assert row.recipient == "bob"
    assert row.amount == 12.5
    assert row.tx_hash == "abc"
    assert row.memo == "rent"
    assert row.ip_addr == "127.0.0.1"
    query, args = connection.fetch_calls[0]
    assert "FROM transactions WHERE id > $1 ORDER BY id" in query
    assert args == (0,)


async def test_blocks_list_for_export_maps_found_blocks() -> None:
    database, connection = _database()
    ts = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    connection.rows = [
        {
            "hash": "block-hash",
            "ts": ts,
            "finder": "alice",
            "amount": Decimal("10.5000000000"),
        }
    ]

    rows = await BlocksRepository(database).list_for_export()

    assert len(rows) == 1
    assert rows[0].hash == "block-hash"
    assert rows[0].ts == ts
    assert rows[0].finder == "alice"
    assert rows[0].amount == Decimal("10.5")
    query, args = connection.fetch_calls[0]
    assert "FROM blocks ORDER BY ts, hash" in query
    assert args == ()


async def test_users_list_balances_for_export_returns_positive_balances() -> None:
    database, connection = _database()
    connection.rows = [
        {"username": "alice", "balance": Decimal("12.5000000000")},
        {"username": "bob", "balance": Decimal("1.0000000000")},
    ]

    rows = await UserRepository(database).list_balances_for_export()

    assert [(row.username, row.balance) for row in rows] == [
        ("alice", Decimal("12.5")),
        ("bob", Decimal("1")),
    ]
    query, args = connection.fetch_calls[0]
    assert "WHERE balance > 0" in query
    assert "ORDER BY balance DESC, username" in query
    assert args == ()


async def test_users_list_banned_usernames_returns_sorted_names() -> None:
    database, connection = _database()
    connection.rows = [{"username": "mallory"}, {"username": "eve"}]

    banned = await UserRepository(database).list_banned_usernames()

    assert banned == ("mallory", "eve")
    query, args = connection.fetch_calls[0]
    assert "FROM users WHERE ban <> 0 ORDER BY username" in query
    assert args == ()


async def test_users_get_email_returns_address_or_none() -> None:
    database, connection = _database()
    connection.row = {"email": "alice@example.com"}

    assert await UserRepository(database).get_email("alice") == "alice@example.com"
    connection.row = {"email": None}
    assert await UserRepository(database).get_email("alice") is None
    connection.row = None
    assert await UserRepository(database).get_email("missing") is None
    query, args = connection.fetchrow_calls[0]
    assert "SELECT email FROM users WHERE username = $1" in query
    assert args == ("alice",)


async def test_users_get_api_stats_returns_totals_and_richest() -> None:
    database, connection = _database()
    connection.row = {
        "registered_users": 3,
        "total_balance": Decimal("15.5000000000"),
    }
    connection.rows = [
        {"username": "alice", "balance": Decimal("12.5000000000")},
        {"username": "bob", "balance": Decimal("3.0000000000")},
    ]

    stats = await UserRepository(database).get_api_stats(limit=2)

    assert stats.registered_users == 3
    assert stats.total_balance == Decimal("15.5")
    assert [(row.username, row.balance) for row in stats.richest] == [
        ("alice", Decimal("12.5")),
        ("bob", Decimal("3")),
    ]
    totals_query, totals_args = connection.fetchrow_calls[0]
    assert "COALESCE(SUM(balance), 0)" in totals_query
    assert totals_args == ()
    query, args = connection.fetch_calls[0]
    assert "ORDER BY balance DESC, username LIMIT $1" in query
    assert args == (2,)


async def test_prices_latest_prices_returns_latest_row_per_asset() -> None:
    database, connection = _database()
    connection.rows = [
        {"asset": "bch", "price": Decimal("0.0000300000")},
        {"asset": "xmg", "price": Decimal("0.0002500000")},
    ]

    prices = await PriceRepository(database).latest_prices()

    assert prices == {
        "bch": Decimal("0.00003"),
        "xmg": Decimal("0.00025"),
    }
    query, args = connection.fetch_calls[0]
    assert "SELECT DISTINCT ON (asset) asset, price" in query
    assert "ORDER BY asset, day DESC" in query
    assert args == ()


async def test_blocks_get_chain_state_returns_counters() -> None:
    database, connection = _database()
    connection.row = {"blocks": 123, "last_block_hash": "latest-hash"}

    state = await BlocksRepository(database).get_chain_state()

    assert state.blocks == 123
    assert state.last_block_hash == "latest-hash"
    query, args = connection.fetchrow_calls[0]
    assert "FROM chain_state WHERE one_row" in query
    assert args == ()


async def test_pools_list_for_export_maps_legacy_columns() -> None:
    database, connection = _database()
    lastsync = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    connection.rows = [
        {
            "identifier": "pool-1",
            "name": "Pool One",
            "ip": "pool.example",
            "port": 2811,
            "status": "True",
            "hidden": False,
            "cpu": 1.5,
            "ram": 2.5,
            "connections": 4,
            "icon": "fa-server",
            "lastsync": lastsync,
            "region": "EU",
            "type": "Official",
            "disabled": False,
            "url": "https://pool.example",
        }
    ]

    rows = await PoolsRepository(database).list_for_export()

    assert len(rows) == 1
    row = rows[0]
    assert row.identifier == "pool-1"
    assert row.ip == "pool.example"
    assert row.port == 2811
    assert row.status == "True"
    assert row.hidden is False
    assert row.lastsync == int(lastsync.timestamp())
    assert row.pool_type == "Official"
    assert row.disabled is False
    assert row.url == "https://pool.example"
    query, args = connection.fetch_calls[0]
    assert "COALESCE(host, host(ip)) AS ip" in query
    assert args == ()
