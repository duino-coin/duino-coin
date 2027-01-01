"""Alt accounts and chain accounts repository."""

from dataclasses import dataclass
from datetime import datetime
from ipaddress import IPv4Address, IPv6Address, ip_address

from duco_server.infra.db import Database

IPAddress = IPv4Address | IPv6Address


@dataclass(frozen=True, slots=True)
class LegacyAltAccountRow:
    """Aggregated legacy `alt_accounts.db :: alt_accounts` row."""

    ip_addr: str
    usernames: str
    changed_at: datetime | None


class AltsRepository:
    """Parameterized queries for normalized alt-account and chain-account tables."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_usernames_for_ip(self, ip: str | IPAddress) -> tuple[str, ...]:
        """Return usernames associated with an IP in CSV-order position."""
        address = _parse_ip(ip)
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT username FROM alt_accounts WHERE ip_addr = $1 ORDER BY position, username",
                address,
            )
        return tuple(str(row["username"]) for row in rows)

    async def add_alt_username(self, ip: str | IPAddress, username: str) -> bool:
        """Insert a new (ip, username) row at the next position; False if it exists."""
        address = _parse_ip(ip)
        async with self._database.acquire() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO alt_accounts (ip_addr, username, position) "
                "VALUES ($1, $2, COALESCE("
                "(SELECT MAX(position) + 1 FROM alt_accounts WHERE ip_addr = $1), 0)) "
                "ON CONFLICT (ip_addr, username) DO NOTHING "
                "RETURNING username",
                address,
                username,
            )
        return inserted is not None

    async def list_legacy_alt_accounts(self) -> tuple[LegacyAltAccountRow, ...]:
        """Aggregate normalized rows back into legacy CSV-usernames rows."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT host(ip_addr) AS ip_addr, "
                "string_agg(username, ',' ORDER BY position, username) AS usernames, "
                "MAX(changed_at) AS changed_at "
                "FROM alt_accounts "
                "GROUP BY ip_addr "
                "ORDER BY ip_addr"
            )
        return tuple(
            LegacyAltAccountRow(
                ip_addr=str(row["ip_addr"]),
                usernames=str(row["usernames"]),
                changed_at=row["changed_at"],
            )
            for row in rows
        )

    async def list_ips_for_username(self, username: str) -> tuple[str, ...]:
        """Return all IPs associated with a username."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT host(ip_addr) AS ip_addr "
                "FROM alt_accounts "
                "WHERE username = $1 "
                "ORDER BY ip_addr",
                username,
            )
        return tuple(str(row["ip_addr"]) for row in rows)

    async def list_chain_accounts(self) -> tuple[tuple[str, str], ...]:
        """Return all chain-account bindings ordered by address."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT address, username FROM chain_accounts ORDER BY address"
            )
        return tuple((str(row["address"]), str(row["username"])) for row in rows)

    async def get_chain_account(self, address: str) -> str | None:
        """Return the username bound to a chain address, or None if unbound."""
        async with self._database.acquire() as connection:
            username = await connection.fetchval(
                "SELECT username FROM chain_accounts WHERE address = $1",
                address,
            )
        return None if username is None else str(username)

    async def add_chain_account(self, address: str, username: str) -> bool:
        """Bind a chain address to a username, reporting duplicate addresses."""
        async with self._database.acquire() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO chain_accounts (address, username) "
                "VALUES ($1, $2) "
                "ON CONFLICT (address) DO NOTHING "
                "RETURNING address",
                address,
                username,
            )
        return inserted is not None


def _parse_ip(value: str | IPAddress) -> IPAddress:
    if isinstance(value, (IPv4Address, IPv6Address)):
        return value
    return ip_address(value.strip())
