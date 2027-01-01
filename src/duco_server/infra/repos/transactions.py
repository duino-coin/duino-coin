"""Transactions repository."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address
from secrets import token_hex

from duco_server.domain.pools import (
    MAX_POOL_DAILY_REWARD,
    PoolDisabledError,
    PoolRewardBatch,
    PoolRewardCapError,
    reward_idempotency_key,
)
from duco_server.infra.db import Database

TX_HASH_BYTES = 20
IPAddress = IPv4Address | IPv6Address


class TransferOutcomeStatus(StrEnum):
    """Outcome category of an internal transfer transaction."""

    COMPLETED = "completed"
    SELF_TRANSFER = "self_transfer"
    SENDER_NOT_FOUND = "sender_not_found"
    RECIPIENT_NOT_FOUND = "recipient_not_found"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    BANNED = "banned"


@dataclass(frozen=True, slots=True)
class TransferOutcome:
    """Result of attempting an atomic transfer."""

    status: TransferOutcomeStatus
    tx_hash: str | None = None

    def __bool__(self) -> bool:
        return self.status is TransferOutcomeStatus.COMPLETED


@dataclass(frozen=True, slots=True)
class TransactionRecord:
    """Transaction row needed by protocol history responses."""

    ts: datetime
    username: str
    delta: Decimal
    recipient: str | None
    memo: str | None
    tx_hash: str | None


@dataclass(frozen=True, slots=True)
class RewardCreditResult:
    """Outcome of crediting one pool reward batch."""

    credited: int
    skipped: int


@dataclass(frozen=True, slots=True)
class TransactionExportRow:
    """Legacy `transactions.db :: Transactions` row materialized by the exporter."""

    id: int
    timestamp: int
    username: str
    recipient: str | None
    amount: float
    tx_hash: str | None
    memo: str | None
    ip_addr: str | None


class TransactionRepository:
    """Atomic balance movements and transaction history queries."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def transfer(
        self,
        *,
        sender: str,
        recipient: str,
        amount: Decimal,
        memo: str,
        ip_addr: IPAddress | None = None,
    ) -> TransferOutcome:
        """Atomically debit the sender, credit the recipient and record the transfer."""
        if sender == recipient:
            return TransferOutcome(status=TransferOutcomeStatus.SELF_TRANSFER)
        if not amount.is_finite() or amount <= 0:
            raise ValueError("transfer amount must be finite and positive")

        usernames = sorted((sender, recipient))
        tx_hash = token_hex(TX_HASH_BYTES)
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT username, balance, ban FROM users "
                "WHERE username = ANY($1::text[]) "
                "ORDER BY username FOR UPDATE",
                usernames,
            )
            balances = {str(row["username"]): Decimal(str(row["balance"])) for row in rows}
            banned: set[str] = set()
            for row in rows:
                try:
                    ban_value = int(row["ban"])
                except (KeyError, IndexError):
                    ban_value = 0
                if ban_value != 0:
                    banned.add(str(row["username"]))
            if sender not in balances:
                return TransferOutcome(status=TransferOutcomeStatus.SENDER_NOT_FOUND)
            if recipient not in balances:
                return TransferOutcome(status=TransferOutcomeStatus.RECIPIENT_NOT_FOUND)
            if sender in banned:
                return TransferOutcome(status=TransferOutcomeStatus.BANNED)
            if balances[sender] < amount:
                return TransferOutcome(status=TransferOutcomeStatus.INSUFFICIENT_FUNDS)

            await connection.execute(
                "UPDATE users "
                "SET balance = CASE WHEN username = $1 THEN balance - $2 "
                "ELSE balance + $2 END, "
                "version = version + 1 "
                "WHERE username IN ($1, $3)",
                sender,
                amount,
                recipient,
            )
            await connection.execute(
                "INSERT INTO transactions "
                "(username, delta, kind, recipient, memo, tx_hash, ip_addr) "
                "VALUES ($1, $2, 'transfer', $3, $4, $5, $6)",
                sender,
                -amount,
                recipient,
                memo,
                tx_hash,
                ip_addr,
            )
        return TransferOutcome(
            status=TransferOutcomeStatus.COMPLETED,
            tx_hash=tx_hash,
        )

    async def get_recent_for_user(
        self,
        username: str,
        limit: int,
    ) -> tuple[TransactionRecord, ...]:
        """Fetch the newest transactions where a user is sender or recipient."""
        if limit <= 0:
            raise ValueError("transaction limit must be positive")
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT ts, username, delta, recipient, memo, tx_hash "
                "FROM transactions "
                "WHERE username = $1 OR recipient = $1 "
                "ORDER BY id DESC LIMIT $2",
                username,
                limit,
            )
        return tuple(
            TransactionRecord(
                ts=row["ts"],
                username=str(row["username"]),
                delta=Decimal(str(row["delta"])),
                recipient=None if row["recipient"] is None else str(row["recipient"]),
                memo=None if row["memo"] is None else str(row["memo"]),
                tx_hash=None if row["tx_hash"] is None else str(row["tx_hash"]),
            )
            for row in rows
        )

    async def credit_pool_rewards(
        self,
        *,
        pool_id: str,
        pool_name: str,
        batch: PoolRewardBatch,
    ) -> RewardCreditResult:
        """Atomically credit pool rewards once per `pool_id:batch_id:entry_id` key."""
        credited = 0
        skipped = 0
        # Public memos must never contain the pool identifier (it is a credential).
        memo = f"pool reward {pool_name} batch {batch.batch_id}"
        ordered_entries = sorted(batch.entries, key=lambda item: (item.username, item.entry_id))
        batch_total = sum((entry.amount for entry in ordered_entries), Decimal(0))
        async with self._database.transaction() as connection:
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                pool_id,
            )
            enabled = await connection.fetchval(
                "SELECT NOT disabled FROM pools WHERE identifier = $1 FOR SHARE",
                pool_id,
            )
            if enabled is not True:
                raise PoolDisabledError("pool is disabled or missing")
            today_total = Decimal(
                str(
                    await connection.fetchval(
                        "SELECT COALESCE(SUM(delta), 0) FROM transactions "
                        "WHERE kind = 'reward' "
                        "AND left(idempotency_key, length($1) + 1) = $1 || ':' "
                        "AND ts >= date_trunc('day', now())",
                        pool_id,
                    )
                )
            )
            if today_total + batch_total > MAX_POOL_DAILY_REWARD:
                raise PoolRewardCapError("pool daily reward cap exceeded")
            for entry in ordered_entries:
                key = reward_idempotency_key(pool_id, batch.batch_id, entry.entry_id)
                inserted = await connection.fetchval(
                    "INSERT INTO transactions "
                    "(username, delta, kind, memo, idempotency_key) "
                    "SELECT $1, $2, 'reward', $3, $4 "
                    "WHERE EXISTS (SELECT 1 FROM users WHERE username = $1) "
                    "ON CONFLICT (idempotency_key) DO NOTHING "
                    "RETURNING id",
                    entry.username,
                    entry.amount,
                    memo,
                    key,
                )
                if inserted is None:
                    skipped += 1
                    continue
                updated = await connection.fetchval(
                    "UPDATE users "
                    "SET balance = balance + $2, version = version + 1 "
                    "WHERE username = $1 "
                    "RETURNING username",
                    entry.username,
                    entry.amount,
                )
                if updated is None:
                    raise RuntimeError("reward recipient disappeared during settlement")
                credited += 1
        return RewardCreditResult(credited=credited, skipped=skipped)

    async def list_for_export(self) -> tuple[TransactionExportRow, ...]:
        """Return every transaction in legacy `Transactions` column format."""
        return await self.list_for_export_after(0)

    async def list_for_export_after(self, after_id: int) -> tuple[TransactionExportRow, ...]:
        """Return transactions with `id > after_id` in legacy `Transactions` format."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT id, ts, username, delta, recipient, memo, tx_hash, "
                "host(ip_addr) AS ip_addr "
                "FROM transactions "
                "WHERE id > $1 "
                "ORDER BY id",
                after_id,
            )
        return tuple(
            TransactionExportRow(
                id=int(row["id"]),
                timestamp=_unix_timestamp(row["ts"]),
                username=str(row["username"]),
                recipient=None if row["recipient"] is None else str(row["recipient"]),
                amount=float(abs(Decimal(str(row["delta"])))),
                tx_hash=None if row["tx_hash"] is None else str(row["tx_hash"]),
                memo=None if row["memo"] is None else str(row["memo"]),
                ip_addr=None if row["ip_addr"] is None else str(row["ip_addr"]),
            )
            for row in rows
        )


def _unix_timestamp(value: datetime) -> int:
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return int(value.timestamp())
