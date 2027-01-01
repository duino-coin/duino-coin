"""Pools repository: registration, login status, sync and removal."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address

from duco_server.infra.db import Database


class PoolRegistrationOutcome(StrEnum):
    """Result of registering a pool identifier."""

    CREATED = "created"
    ALREADY_EXISTS = "already_exists"


@dataclass(frozen=True, slots=True)
class PoolSummary:
    """Pool row exposed to the admin CLI."""

    identifier: str
    name: str
    host: str | None
    ip: str | None
    port: int | None
    status: str
    hidden: bool
    cpu: float | None
    ram: float | None
    connections: int
    lastsync: datetime | None
    disabled: bool
    secret_configured: bool = False


@dataclass(frozen=True, slots=True)
class PoolSettlementTarget:
    """Host/name pair used to fetch reward and worker JSON endpoints."""

    identifier: str
    name: str
    host: str
    migrated: bool = False


@dataclass(frozen=True, slots=True)
class PoolAuthRecord:
    """Pool authentication material; NULL secret_hash means legacy identifier auth."""

    secret_hash: str | None


@dataclass(frozen=True, slots=True)
class PoolExportRow:
    """Legacy `pools_database.db :: PoolList` row materialized by the exporter."""

    identifier: str
    name: str
    ip: str | None
    port: int | None
    status: str
    hidden: bool
    cpu: float | None
    ram: float | None
    connections: int
    icon: str
    lastsync: int | None
    region: str
    pool_type: str
    disabled: bool
    url: str | None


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
        secret_hash: str | None = None,
    ) -> PoolRegistrationOutcome:
        """Insert a new pool, reporting duplicate identifiers without modifying them."""
        async with self._database.acquire() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO pools "
                "(identifier, name, host, ip, port, hidden, status, secret_hash) "
                "VALUES ($1, $2, $3, $4, $5, $6, 'False', $7) "
                "ON CONFLICT (identifier) DO NOTHING "
                "RETURNING identifier",
                identifier,
                name,
                host,
                _parse_ip_address(host),
                port,
                hidden,
                secret_hash,
            )
        if inserted is None:
            return PoolRegistrationOutcome.ALREADY_EXISTS
        return PoolRegistrationOutcome.CREATED

    async def login_pool(
        self,
        *,
        identifier: str,
        host: str | None = None,
        port: int | None = None,
    ) -> bool:
        """Mark an enabled pool online; stored host/port set at registration are kept."""
        del host, port
        async with self._database.acquire() as connection:
            updated = await connection.fetchval(
                "UPDATE pools "
                "SET status = 'True', connections = 0 "
                "WHERE identifier = $1 AND NOT disabled "
                "RETURNING identifier",
                identifier,
            )
        return updated is not None

    async def get_pool_auth(self, identifier: str) -> PoolAuthRecord | None:
        """Return the secret hash for an enabled pool, or None when unavailable."""
        async with self._database.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT secret_hash FROM pools WHERE identifier = $1 AND NOT disabled",
                identifier,
            )
        if row is None:
            return None
        secret_hash = row["secret_hash"]
        return PoolAuthRecord(None if secret_hash is None else str(secret_hash))

    async def set_pool_secret_hash(self, identifier: str, secret_hash: str) -> bool:
        """Enable per-pool secret authentication (or rotate its secret)."""
        async with self._database.acquire() as connection:
            updated = await connection.fetchval(
                "UPDATE pools SET secret_hash = $2 "
                "WHERE identifier = $1 AND NOT disabled "
                "RETURNING identifier",
                identifier,
                secret_hash,
            )
        return updated is not None

    async def consume_settlement_nonce(self, pool_identifier: str, nonce: str) -> bool:
        """Record a one-time settlement nonce; False when it was already used."""
        async with self._database.transaction() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO pool_settlement_nonces (pool_identifier, nonce) "
                "VALUES ($1, $2) "
                "ON CONFLICT (pool_identifier, nonce) DO NOTHING "
                "RETURNING nonce",
                pool_identifier,
                nonce,
            )
            if inserted is None:
                return False
            await connection.execute(
                "DELETE FROM pool_settlement_nonces "
                "WHERE pool_identifier = $1 AND created_at < now() - interval '7 days'",
                pool_identifier,
            )
        return True

    async def release_settlement_nonce(self, pool_identifier: str, nonce: str) -> None:
        """Release a reserved nonce after a failed settlement."""
        async with self._database.acquire() as connection:
            await connection.execute(
                "DELETE FROM pool_settlement_nonces WHERE pool_identifier = $1 AND nonce = $2",
                pool_identifier,
                nonce,
            )

    async def get_pool_name(self, identifier: str) -> str | None:
        """Return the public pool name for an enabled pool, or None when unavailable."""
        async with self._database.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT name FROM pools WHERE identifier = $1 AND NOT disabled",
                identifier,
            )
        if row is None or row["name"] is None:
            return None
        return str(row["name"])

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
                "WHERE identifier = $1 AND NOT disabled "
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

    async def logout_pool(self, identifier: str) -> bool:
        """Mark a pool offline, returning whether it existed."""
        async with self._database.acquire() as connection:
            updated = await connection.fetchval(
                "UPDATE pools SET status = 'False' WHERE identifier = $1 RETURNING identifier",
                identifier,
            )
        return updated is not None

    async def remove_pool(self, identifier: str) -> bool:
        """Delete a pool identifier, returning whether it existed."""
        async with self._database.acquire() as connection:
            deleted = await connection.fetchval(
                "DELETE FROM pools WHERE identifier = $1 RETURNING identifier",
                identifier,
            )
        return deleted is not None

    async def get_settlement_target(self, identifier: str) -> PoolSettlementTarget | None:
        """Return the pool host/name for settlement fetches, or None when unavailable."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT identifier, name, COALESCE(host, host(ip)) AS host, "
                "(secret_hash IS NOT NULL) AS migrated "
                "FROM pools WHERE identifier = $1 AND NOT disabled",
                identifier,
            )
        if not rows or rows[0]["host"] is None:
            return None
        row = rows[0]
        return PoolSettlementTarget(
            identifier=str(row["identifier"]),
            name=str(row["name"]),
            host=str(row["host"]),
            migrated=bool(row["migrated"]),
        )

    async def list_for_export(self) -> tuple[PoolExportRow, ...]:
        """Return all pools in legacy `PoolList` column format."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT identifier, name, COALESCE(host, host(ip)) AS ip, port, "
                "status, hidden, cpu, ram, connections, icon, lastsync, region, "
                "type, disabled, url "
                "FROM pools "
                "ORDER BY identifier"
            )
        return tuple(
            PoolExportRow(
                identifier=str(row["identifier"]),
                name=str(row["name"]),
                ip=None if row["ip"] is None else str(row["ip"]),
                port=None if row["port"] is None else int(row["port"]),
                status=str(row["status"]),
                hidden=bool(row["hidden"]),
                cpu=None if row["cpu"] is None else float(row["cpu"]),
                ram=None if row["ram"] is None else float(row["ram"]),
                connections=int(row["connections"]),
                icon=str(row["icon"]),
                lastsync=_optional_unix_timestamp(row["lastsync"]),
                region=str(row["region"]),
                pool_type=str(row["type"]),
                disabled=bool(row["disabled"]),
                url=None if row["url"] is None else str(row["url"]),
            )
            for row in rows
        )

    async def list_pools(self) -> tuple[PoolSummary, ...]:
        """Return all registered pools ordered by identifier."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT identifier, name, host, host(ip) AS ip, port, status, "
                "hidden, cpu, ram, connections, lastsync, disabled, "
                "(secret_hash IS NOT NULL) AS secret_configured "
                "FROM pools "
                "ORDER BY identifier"
            )
        return tuple(
            PoolSummary(
                identifier=str(row["identifier"]),
                name=str(row["name"]),
                host=None if row["host"] is None else str(row["host"]),
                ip=None if row["ip"] is None else str(row["ip"]),
                port=None if row["port"] is None else int(row["port"]),
                status=str(row["status"]),
                hidden=bool(row["hidden"]),
                cpu=None if row["cpu"] is None else float(row["cpu"]),
                ram=None if row["ram"] is None else float(row["ram"]),
                connections=int(row["connections"]),
                lastsync=row["lastsync"],
                disabled=bool(row["disabled"]),
                secret_configured=bool(row["secret_configured"]),
            )
            for row in rows
        )


def _parse_ip_address(host: str) -> IPv4Address | IPv6Address | None:
    try:
        return ip_address(host)
    except ValueError:
        return None


def _optional_unix_timestamp(value: datetime | None) -> int | None:
    if value is None:
        return None
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return int(aware.timestamp())
