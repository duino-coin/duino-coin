"""Tests for the pools repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv6Address
from typing import Any

import pytest

from duco_server.infra.db import Database
from duco_server.infra.repos.pools import (
    PoolRegistrationOutcome,
    PoolsRepository,
    PoolSummary,
)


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
    """Fake asyncpg connection for pool repository tests."""

    def __init__(self) -> None:
        self.fetchval_result: Any = None
        self.rows: list[dict[str, Any]] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fetch_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.execute_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.transactions: list[FakeTransaction] = []

    def transaction(self) -> FakeTransaction:
        transaction = FakeTransaction()
        self.transactions.append(transaction)
        return transaction

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.calls.append((query, args))
        return self.fetchval_result

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.fetch_calls.append((query, args))
        return self.rows

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.fetch_calls.append((query, args))
        return self.rows[0] if self.rows else None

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


def _repository() -> tuple[PoolsRepository, FakeConnection, FakePool]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return PoolsRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("host", "expected_ip"),
    [
        ("127.0.0.1", IPv4Address("127.0.0.1")),
        ("2001:db8::1", IPv6Address("2001:db8::1")),
        ("pool.example", None),
    ],
)
async def test_add_pool_inserts_parameterized_row(
    host: str,
    expected_ip: IPv4Address | IPv6Address | None,
) -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = "pool-1"

    outcome = await repository.add_pool(
        identifier="pool-1",
        name="Pool One",
        host=host,
        port=2811,
        hidden=True,
    )

    assert outcome is PoolRegistrationOutcome.CREATED
    assert pool.acquire_count == 1
    query, args = connection.calls[0]
    assert query == (
        "INSERT INTO pools "
        "(identifier, name, host, ip, port, hidden, status, secret_hash) "
        "VALUES ($1, $2, $3, $4, $5, $6, 'False', $7) "
        "ON CONFLICT (identifier) DO NOTHING "
        "RETURNING identifier"
    )
    assert args == ("pool-1", "Pool One", host, expected_ip, 2811, True, None)


async def test_add_pool_reports_duplicate_identifier() -> None:
    repository, _, _ = _repository()

    outcome = await repository.add_pool(
        identifier="pool-1",
        name="Pool One",
        host="127.0.0.1",
        port=2811,
        hidden=False,
    )

    assert outcome is PoolRegistrationOutcome.ALREADY_EXISTS


async def test_login_pool_updates_status_and_clears_connections() -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = "pool-1"

    updated = await repository.login_pool(
        identifier="pool-1",
        host="2001:db8::1",
        port=2812,
    )

    assert updated is True
    assert pool.acquire_count == 1
    query, args = connection.calls[0]
    assert query == (
        "UPDATE pools "
        "SET status = 'True', connections = 0 "
        "WHERE identifier = $1 AND NOT disabled "
        "RETURNING identifier"
    )
    assert args == ("pool-1",)


async def test_login_pool_reports_unknown_identifier() -> None:
    repository, _, _ = _repository()

    assert (
        await repository.login_pool(
            identifier="missing",
            host="127.0.0.1",
            port=2811,
        )
        is False
    )


async def test_record_sync_updates_pool_and_adds_blocks_atomically() -> None:
    repository, connection, pool = _repository()
    connection.fetchval_result = "pool-1"

    updated = await repository.record_sync(
        identifier="pool-1",
        cpu=12.5,
        ram=40.0,
        connections=7,
        block_increase=4,
    )

    assert updated is True
    assert pool.acquire_count == 1
    assert len(connection.transactions) == 1
    assert connection.transactions[0].entered is True
    query, args = connection.calls[0]
    assert query == (
        "UPDATE pools "
        "SET cpu = $2, ram = $3, connections = $4, lastsync = now() "
        "WHERE identifier = $1 AND NOT disabled "
        "RETURNING identifier"
    )
    assert args == ("pool-1", 12.5, 40.0, 7)
    assert connection.execute_calls == [
        (
            "UPDATE chain_state SET blocks = blocks + $1 WHERE one_row",
            (4,),
        )
    ]


async def test_record_sync_skips_chain_update_when_block_increase_is_zero() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = "pool-1"

    updated = await repository.record_sync(
        identifier="pool-1",
        cpu=1.0,
        ram=2.0,
        connections=0,
        block_increase=0,
    )

    assert updated is True
    assert connection.execute_calls == []


async def test_record_sync_skips_blocks_for_unknown_pool() -> None:
    repository, connection, _ = _repository()

    updated = await repository.record_sync(
        identifier="missing",
        cpu=1.0,
        ram=2.0,
        connections=0,
        block_increase=9,
    )

    assert updated is False
    assert connection.execute_calls == []


async def test_remove_pool_deletes_and_reports_existence() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = "pool-1"

    assert await repository.remove_pool("pool-1") is True
    query, args = connection.calls[0]
    assert query == "DELETE FROM pools WHERE identifier = $1 RETURNING identifier"
    assert args == ("pool-1",)

    connection.fetchval_result = None
    assert await repository.remove_pool("missing") is False


async def test_get_settlement_target_maps_host_name() -> None:
    repository, connection, _ = _repository()
    connection.rows = [
        {
            "identifier": "pool-1",
            "name": "Pool One",
            "host": "pool.example",
            "migrated": False,
        }
    ]

    target = await repository.get_settlement_target("pool-1")

    assert target is not None
    assert target.identifier == "pool-1"
    assert target.name == "Pool One"
    assert target.host == "pool.example"
    query, args = connection.fetch_calls[0]
    assert "COALESCE(host, host(ip)) AS host" in query
    assert "FROM pools WHERE identifier = $1 AND NOT disabled" in query
    assert args == ("pool-1",)

    connection.rows = []
    assert await repository.get_settlement_target("missing") is None
    connection.rows = [{"identifier": "pool-2", "name": "No Host", "host": None, "migrated": True}]
    assert await repository.get_settlement_target("pool-2") is None


async def test_list_pools_maps_explicit_columns() -> None:
    repository, connection, pool = _repository()
    synced_at = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    connection.rows = [
        {
            "identifier": "pool-1",
            "name": "Pool One",
            "host": "pool.example",
            "ip": None,
            "port": 2811,
            "status": "True",
            "hidden": False,
            "cpu": 12.5,
            "ram": 40.0,
            "connections": 7,
            "lastsync": synced_at,
            "disabled": False,
            "secret_configured": True,
        },
        {
            "identifier": "pool-2",
            "name": "Pool Two",
            "host": None,
            "ip": "127.0.0.1",
            "port": None,
            "status": "False",
            "hidden": True,
            "cpu": None,
            "ram": None,
            "connections": 0,
            "lastsync": None,
            "disabled": True,
            "secret_configured": False,
        },
    ]

    summaries = await repository.list_pools()

    assert pool.acquire_count == 1
    assert summaries == (
        PoolSummary(
            identifier="pool-1",
            name="Pool One",
            host="pool.example",
            ip=None,
            port=2811,
            status="True",
            hidden=False,
            cpu=12.5,
            ram=40.0,
            connections=7,
            lastsync=synced_at,
            disabled=False,
            secret_configured=True,
        ),
        PoolSummary(
            identifier="pool-2",
            name="Pool Two",
            host=None,
            ip="127.0.0.1",
            port=None,
            status="False",
            hidden=True,
            cpu=None,
            ram=None,
            connections=0,
            lastsync=None,
            disabled=True,
            secret_configured=False,
        ),
    )
    query, args = connection.fetch_calls[0]
    assert query == (
        "SELECT identifier, name, host, host(ip) AS ip, port, status, "
        "hidden, cpu, ram, connections, lastsync, disabled, "
        "(secret_hash IS NOT NULL) AS secret_configured "
        "FROM pools "
        "ORDER BY identifier"
    )
    assert args == ()
