"""Queries for legacy SQLite read-models not backed by dedicated repos."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from duco_server.infra.db import Database


@dataclass(frozen=True, slots=True)
class GiftCardRow:
    key: str
    ts: datetime
    username: str
    value: Decimal


@dataclass(frozen=True, slots=True)
class LimitRow:
    username: str
    exlimit: float | None
    last: datetime | None


@dataclass(frozen=True, slots=True)
class NetworkStatRow:
    day: object
    day_unix: int
    registered_users: int
    active_miners: int
    hashrate: str


class LegacyReadModelRepository:
    """Read queries for gift cards, limits and network statistics."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_gift_cards(self) -> tuple[GiftCardRow, ...]:
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT key, ts, username, value FROM gift_cards ORDER BY key"
            )
        return tuple(
            GiftCardRow(
                key=str(row["key"]),
                ts=row["ts"],
                username=str(row["username"]),
                value=Decimal(str(row["value"])),
            )
            for row in rows
        )

    async def list_limits(self) -> tuple[LimitRow, ...]:
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT username, exlimit, last FROM limits ORDER BY username"
            )
        return tuple(
            LimitRow(
                username=str(row["username"]),
                exlimit=None if row["exlimit"] is None else float(row["exlimit"]),
                last=row["last"],
            )
            for row in rows
        )

    async def list_network_stats(self) -> tuple[NetworkStatRow, ...]:
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT day, day_unix, registered_users, active_miners, hashrate "
                "FROM network_stats ORDER BY day_unix"
            )
        return tuple(
            NetworkStatRow(
                day=row["day"],
                day_unix=int(row["day_unix"]),
                registered_users=int(row["registered_users"]),
                active_miners=int(row["active_miners"]),
                hashrate=str(row["hashrate"]),
            )
            for row in rows
        )
