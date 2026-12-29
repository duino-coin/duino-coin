"""Alt accounts and chain accounts repository."""

from ipaddress import IPv4Address, IPv6Address, ip_address

from duco_server.infra.db import Database

IPAddress = IPv4Address | IPv6Address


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
