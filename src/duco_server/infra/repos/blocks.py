"""Blocks repository: found-block export queries."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from duco_server.infra.db import Database


@dataclass(frozen=True, slots=True)
class BlockExportRow:
    """Found block row used by the public `foundBlocks.json` read-model."""

    hash: str
    ts: datetime
    finder: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class ChainState:
    """Single-row blockchain counters embedded in `api.json`."""

    blocks: int
    last_block_hash: str


class BlocksRepository:
    """Parameterized queries for found blocks and chain state."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get_chain_state(self) -> ChainState:
        """Return the current block count and last block hash."""
        async with self._database.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT blocks, last_block_hash FROM chain_state WHERE one_row"
            )
        if row is None:
            raise RuntimeError("chain_state row is missing")
        return ChainState(
            blocks=int(row["blocks"]),
            last_block_hash=str(row["last_block_hash"]),
        )

    async def list_for_export(self) -> tuple[BlockExportRow, ...]:
        """Return all found blocks in deterministic time order."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT hash, ts, finder, amount FROM blocks ORDER BY ts, hash"
            )
        return tuple(
            BlockExportRow(
                hash=str(row["hash"]),
                ts=row["ts"],
                finder=str(row["finder"]),
                amount=Decimal(str(row["amount"])),
            )
            for row in rows
        )
