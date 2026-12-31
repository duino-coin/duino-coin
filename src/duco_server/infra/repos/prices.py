"""Price history repository."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from duco_server.infra.db import Database


@dataclass(frozen=True, slots=True)
class PriceHistoryRow:
    """Price history row cloned into legacy `prices_<asset>` tables."""

    asset: str
    day_unix: int
    day: date
    price: Decimal


class PriceRepository:
    """Parameterized upserts for daily asset prices."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_history(self) -> tuple[PriceHistoryRow, ...]:
        """Return all price history rows ordered by asset and day."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT asset, day_unix, day, price FROM price_history ORDER BY asset, day_unix"
            )
        return tuple(
            PriceHistoryRow(
                asset=str(row["asset"]),
                day_unix=int(row["day_unix"]),
                day=row["day"],
                price=Decimal(str(row["price"])),
            )
            for row in rows
        )

    async def latest_prices(self) -> dict[str, Decimal]:
        """Return the most recent stored price for every asset."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT DISTINCT ON (asset) asset, price "
                "FROM price_history "
                "ORDER BY asset, day DESC"
            )
        return {str(row["asset"]): Decimal(str(row["price"])) for row in rows}

    async def upsert_prices(
        self,
        prices: Mapping[str, Decimal],
        *,
        day: date,
        day_unix: int,
    ) -> None:
        """Insert or replace all asset prices for one UTC day in a transaction."""
        if not prices:
            return
        if day_unix < 0:
            raise ValueError("day_unix must not be negative")
        validated: list[tuple[str, Decimal]] = []
        for asset, price in prices.items():
            if not asset or any(ord(char) < 32 or ord(char) == 127 for char in asset):
                raise ValueError("asset name must be a non-empty single line")
            if not price.is_finite() or price < 0:
                raise ValueError("price must be finite and non-negative")
            validated.append((asset, price))

        async with self._database.transaction() as connection:
            for asset, price in validated:
                await connection.execute(
                    "INSERT INTO price_history (asset, day, day_unix, price) "
                    "VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (asset, day) DO UPDATE "
                    "SET day_unix = EXCLUDED.day_unix, price = EXCLUDED.price",
                    asset,
                    day,
                    day_unix,
                    price,
                )
