"""Tests for the pools repository."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv4Address, IPv6Address
from typing import Any

import pytest

from duco_server.infra.db import Database
from duco_server.infra.repos.pools import PoolRegistrationOutcome, PoolsRepository


class FakeConnection:
    """Fake asyncpg connection for pool repository tests."""

    def __init__(self) -> None:
        self.fetchval_result: Any = None
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.calls.append((query, args))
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
        "INSERT INTO pools (identifier, name, host, ip, port, hidden, status) "
        "VALUES ($1, $2, $3, $4, $5, $6, 'False') "
        "ON CONFLICT (identifier) DO NOTHING "
        "RETURNING identifier"
    )
    assert args == ("pool-1", "Pool One", host, expected_ip, 2811, True)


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
        "SET host = $2, ip = $3, port = $4, status = 'True', connections = 0 "
        "WHERE identifier = $1 "
        "RETURNING identifier"
    )
    assert args == ("pool-1", "2001:db8::1", IPv6Address("2001:db8::1"), 2812)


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


async def test_remove_pool_deletes_and_reports_existence() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = "pool-1"

    assert await repository.remove_pool("pool-1") is True
    query, args = connection.calls[0]
    assert query == "DELETE FROM pools WHERE identifier = $1 RETURNING identifier"
    assert args == ("pool-1",)

    connection.fetchval_result = None
    assert await repository.remove_pool("missing") is False
