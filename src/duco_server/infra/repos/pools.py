"""Pools repository: registration, login status and removal."""

from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address

from duco_server.infra.db import Database


class PoolRegistrationOutcome(StrEnum):
    """Result of registering a pool identifier."""

    CREATED = "created"
    ALREADY_EXISTS = "already_exists"


class PoolsRepository:
    """Parameterized queries for the master server pool list."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool,
    ) -> PoolRegistrationOutcome:
        """Insert a new pool, reporting duplicate identifiers without modifying them."""
        async with self._database.acquire() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO pools (identifier, name, host, ip, port, hidden, status) "
                "VALUES ($1, $2, $3, $4, $5, $6, 'False') "
                "ON CONFLICT (identifier) DO NOTHING "
                "RETURNING identifier",
                identifier,
                name,
                host,
                _parse_ip_address(host),
                port,
                hidden,
            )
        if inserted is None:
            return PoolRegistrationOutcome.ALREADY_EXISTS
        return PoolRegistrationOutcome.CREATED

    async def login_pool(self, *, identifier: str, host: str, port: int) -> bool:
        """Mark an existing pool as online and refresh its connection details."""
        async with self._database.acquire() as connection:
            updated = await connection.fetchval(
                "UPDATE pools "
                "SET host = $2, ip = $3, port = $4, status = 'True', connections = 0 "
                "WHERE identifier = $1 "
                "RETURNING identifier",
                identifier,
                host,
                _parse_ip_address(host),
                port,
            )
        return updated is not None

    async def record_sync(
        self,
        *,
        identifier: str,
        cpu: float,
        ram: float,
        connections: int,
        block_increase: int,
    ) -> bool:
        """Update pool telemetry and add reported blocks in one transaction."""
        async with self._database.transaction() as connection:
            updated = await connection.fetchval(
                "UPDATE pools "
                "SET cpu = $2, ram = $3, connections = $4, lastsync = now() "
                "WHERE identifier = $1 "
                "RETURNING identifier",
                identifier,
                cpu,
                ram,
                connections,
            )
            if updated is None:
                return False
            if block_increase > 0:
                await connection.execute(
                    "UPDATE chain_state SET blocks = blocks + $1 WHERE one_row",
                    block_increase,
                )
        return True

    async def remove_pool(self, identifier: str) -> bool:
        """Delete a pool identifier, returning whether it existed."""
        async with self._database.acquire() as connection:
            deleted = await connection.fetchval(
                "DELETE FROM pools WHERE identifier = $1 RETURNING identifier",
                identifier,
            )
        return deleted is not None


def _parse_ip_address(host: str) -> IPv4Address | IPv6Address | None:
    try:
        return ip_address(host)
    except ValueError:
        return None
