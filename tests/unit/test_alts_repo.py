"""Tests for the alt-account and chain-account repository."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv4Address, IPv6Address
from typing import Any

import pytest

from duco_server.infra.db import Database
from duco_server.infra.repos.alts import AltsRepository


class FakeConnection:
    """Fake asyncpg connection recording fetch/fetchval calls."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fetchval_result: Any = None
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append(("fetch", query, args))
        return self.rows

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


def _repository() -> tuple[AltsRepository, FakeConnection, FakePool]:
    connection = FakeConnection()
    pool = FakePool(connection)
    return AltsRepository(Database(pool)), connection, pool  # type: ignore[arg-type]


async def test_list_usernames_for_ip_orders_by_position() -> None:
    repository, connection, _ = _repository()
    connection.rows = [{"username": "alice"}, {"username": "bob"}]

    usernames = await repository.list_usernames_for_ip("192.0.2.10")

    assert usernames == ("alice", "bob")
    kind, query, args = connection.calls[0]
    assert kind == "fetch"
    assert "FROM alt_accounts WHERE ip_addr = $1" in query
    assert "ORDER BY position, username" in query
    assert args == (IPv4Address("192.0.2.10"),)


async def test_list_usernames_rejects_invalid_ip_before_query() -> None:
    repository, connection, pool = _repository()

    with pytest.raises(ValueError, match="address"):
        await repository.list_usernames_for_ip("not-an-ip")

    assert pool.acquire_count == 0
    assert connection.calls == []


async def test_add_alt_username_inserts_next_position() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = "alice"

    inserted = await repository.add_alt_username("2001:db8::1", "alice")

    assert inserted is True
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert "INSERT INTO alt_accounts" in query
    assert "MAX(position) + 1" in query
    assert "ON CONFLICT (ip_addr, username) DO NOTHING" in query
    assert args == (IPv6Address("2001:db8::1"), "alice")


async def test_add_alt_username_reports_duplicate() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = None

    assert await repository.add_alt_username("192.0.2.10", "alice") is False


async def test_chain_account_get_and_add() -> None:
    repository, connection, _ = _repository()
    connection.fetchval_result = None
    assert await repository.get_chain_account("addr-1") is None
    kind, query, args = connection.calls[0]
    assert kind == "fetchval"
    assert "SELECT username FROM chain_accounts WHERE address = $1" in query
    assert args == ("addr-1",)

    connection.fetchval_result = "alice"
    assert await repository.get_chain_account("addr-1") == "alice"

    connection.fetchval_result = "addr-1"
    assert await repository.add_chain_account("addr-1", "alice") is True
    kind, query, args = connection.calls[-1]
    assert kind == "fetchval"
    assert "INSERT INTO chain_accounts (address, username)" in query
    assert "ON CONFLICT (address) DO NOTHING" in query
    assert args == ("addr-1", "alice")

    connection.fetchval_result = None
    assert await repository.add_chain_account("addr-1", "bob") is False
