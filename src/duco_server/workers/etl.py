"""Legacy SQLite to PostgreSQL ETL for the documented Duino-Coin tables."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import re
import sqlite3
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Final

from duco_server.config import get_admin_settings
from duco_server.infra.db import Database

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE: Final = 1000
LEGACY_EPOCH_CREATED: Final = datetime(2021, 8, 23, tzinfo=UTC)
TABLE_NAMES: Final = (
    "users",
    "blocks",
    "chain_state",
    "pools",
    "transactions",
    "alt_accounts",
    "chain_accounts",
    "gift_cards",
    "limits",
    "price_history",
    "network_stats",
    "balance_history",
    "iot_readings",
    "ducocube_daily_profits",
    "ducocube_users",
    "temporary_tokens",
    "alt_addresses",
)


@dataclass(slots=True)
class TableReport:
    """Per-table counters and skip reasons."""

    table: str
    read: int = 0
    written: int = 0
    skipped: int = 0
    reasons: Counter[str] = field(default_factory=Counter)
    error: str | None = None


@dataclass(slots=True)
class EtlReport:
    """Aggregate ETL report for every processed table."""

    tables: dict[str, TableReport] = field(default_factory=dict)

    def table(self, name: str) -> TableReport:
        return self.tables.setdefault(name, TableReport(name))


def _decode_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, memoryview):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _optional_text(value: object, *, none_strings: frozenset[str] = frozenset()) -> str | None:
    if value is None:
        return None
    text = _decode_text(value)
    if text in none_strings or text == "":
        return None
    return text


def _decimal(value: object, *, default: Decimal = Decimal(0)) -> Decimal:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    try:
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="strict")
        parsed = Decimal(str(value))
    except (InvalidOperation, UnicodeDecodeError, ValueError):
        return default
    if not parsed.is_finite():
        return default
    return round(parsed, 10)


def _integer(value: object, *, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="strict")
        return int(float(str(value)))
    except (UnicodeDecodeError, ValueError, OverflowError):
        return default


def _bool_text(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return _decode_text(value).strip().lower() in {"true", "1", "yes"}


def _parse_datetime_text(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _epoch_datetime(value)
    text = _decode_text(value).strip()
    if not text:
        return None
    if text.startswith("before 23.08.2021"):
        return LEGACY_EPOCH_CREATED
    for fmt in (
        "%d/%m/%Y %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%m/%d/%Y-%H:%M:%S",
    ):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _epoch_datetime(value: object) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        timestamp = float(_decode_text(value))
    except (TypeError, ValueError):
        return None
    if timestamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_ip(value: object) -> str | None:
    text = _optional_text(value, none_strings=frozenset({"None", "null", "NULL"}))
    if text is None:
        return None
    try:
        return str(ip_address(text.strip()))
    except ValueError:
        return None


def parse_rig_verified(value: object) -> tuple[bool, datetime | None, str | None]:
    """Map legacy rig_verified strings to (bool, timestamp, actor)."""
    if value is None:
        return False, None, None
    text = _decode_text(value).strip()
    if not text:
        return False, None, None
    verified = "yes" in text.lower()
    if text.lower() == "no":
        return False, None, None
    separator = "@" if "@" in text else ","
    parts = [part.strip() for part in text.split(separator)]
    timestamp: datetime | None = None
    actor: str | None = None
    if len(parts) >= 2:
        try:
            seconds = float(parts[1])
            if seconds > 0:
                timestamp = datetime.fromtimestamp(seconds, tz=UTC)
        except (ValueError, OverflowError, OSError):
            timestamp = None
    if len(parts) >= 3 and parts[2]:
        actor = parts[2][:128]
    return verified, timestamp, actor


def _parse_miner_password(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value if -2_147_483_648 <= value <= 2_147_483_647 else None
    if isinstance(value, bytes):
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    else:
        text = str(value)
    if not text or text.lower() in {"none", "null", "0"}:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    try:
        return int(decoded)
    except ValueError:
        return None


def _open_sqlite(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _rows(connection: sqlite3.Connection, query: str) -> Iterator[sqlite3.Row]:
    cursor = connection.execute(query)
    while True:
        batch = cursor.fetchmany(1000)
        if not batch:
            break
        yield from batch


class LegacyEtl:
    """Read legacy SQLite files from a master-server directory into PostgreSQL."""

    def __init__(
        self,
        database: Database,
        legacy_dir: Path,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        overwrite: bool = False,
    ) -> None:
        if batch_size <= 0:
            raise ValueError("ETL batch size must be positive")
        self._database = database
        self._legacy_dir = legacy_dir
        self._batch_size = batch_size
        self._overwrite = overwrite
        self.report = EtlReport()
        self._valid_usernames: set[str] = set()
        self._pool_names: dict[str, str] = {}

    def _exists(self, relative: str) -> bool:
        return (self._legacy_dir / relative).is_file()

    async def run(self, tables: Sequence[str] | None = None) -> EtlReport:
        selected = list(TABLE_NAMES if tables is None else tables)
        unknown = set(selected) - set(TABLE_NAMES)
        if unknown:
            raise ValueError(f"unknown ETL tables: {', '.join(sorted(unknown))}")
        self._valid_usernames = self._load_usernames()
        self._pool_names = self._load_pool_names()
        handlers = {
            "users": self.sync_users,
            "blocks": self.sync_blocks,
            "chain_state": self.sync_chain_state,
            "pools": self.sync_pools,
            "transactions": self.sync_transactions,
            "alt_accounts": self.sync_alt_accounts,
            "chain_accounts": self.sync_chain_accounts,
            "gift_cards": self.sync_gift_cards,
            "limits": self.sync_limits,
            "price_history": self.sync_price_history,
            "network_stats": self.sync_network_stats,
            "balance_history": self.sync_balance_history,
            "iot_readings": self.sync_iot_readings,
            "ducocube_daily_profits": self.sync_ducocube_daily_profits,
            "ducocube_users": self.sync_ducocube_users,
            "temporary_tokens": self.sync_temporary_tokens,
            "alt_addresses": self.sync_alt_addresses,
        }
        for name in selected:
            report = self.report.table(name)
            try:
                async for _ in handlers[name](report):
                    pass
            except Exception as exc:
                report.error = str(exc)
                logger.exception("ETL table %s failed", name)
        return self.report

    def _load_usernames(self) -> set[str]:
        path = self._legacy_dir / "config" / "crypto_database.db"
        if not path.is_file():
            return set()
        connection = _open_sqlite(path)
        try:
            return {
                _decode_text(row["username"])
                for row in connection.execute("SELECT username FROM Users")
                if row["username"] is not None
            }
        finally:
            connection.close()

    def _load_pool_names(self) -> dict[str, str]:
        path = self._legacy_dir / "config" / "pools_database.db"
        if not path.is_file():
            return {}
        try:
            connection = _open_sqlite(path)
            try:
                rows = connection.execute("SELECT identifier, name FROM PoolList").fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            return {}
        names: dict[str, str] = {}
        for row in rows:
            identifier = _decode_text(row["identifier"])
            name = _decode_text(row["name"]).strip()
            if identifier and name:
                names[identifier] = name
        return names

    def _sanitize_transaction_memo(self, memo: str | None) -> str | None:
        if not memo:
            return memo
        match = re.match(r"^pool reward ([A-Za-z0-9_.-]{1,64}) batch ", memo)
        if match is None:
            return memo
        identifier = match.group(1)
        pool_name = self._pool_names.get(identifier, "unknown")
        return "pool reward " + pool_name + " batch " + memo[match.end() :]

    async def _write_table(
        self,
        report: TableReport,
        query: str,
        rows: Iterable[tuple[Any, ...] | None],
    ) -> AsyncIterator[int]:
        batch: list[tuple[Any, ...]] = []
        async with self._database.transaction() as connection:
            for payload in _batches(rows, batch, self._batch_size):
                await connection.executemany(query, payload)
                report.written += len(payload)
                yield len(payload)

    def _skip(self, report: TableReport, reason: str) -> None:
        report.skipped += 1
        report.reasons[reason] += 1

    async def sync_users(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/crypto_database.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        insert_head = (
            "INSERT INTO users "
            "(username, password_hash, email, balance, created_at, rig_verified, "
            "rig_verified_at, rig_verified_by, last_seen, stake, warnings, ban_reason, "
            "ban, max_miners, reg_country, trustscore, miner_password, version) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,0) "
        )
        if self._overwrite:
            query = (
                insert_head + "ON CONFLICT (username) DO UPDATE SET "  # noqa: S608
                "password_hash = EXCLUDED.password_hash, "
                "email = CASE WHEN EXCLUDED.email IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM users AS other WHERE lower(other.email) = lower(EXCLUDED.email) "
                "AND other.username <> EXCLUDED.username) THEN users.email "
                "ELSE EXCLUDED.email END, "
                "balance = EXCLUDED.balance, created_at = EXCLUDED.created_at, "
                "rig_verified = EXCLUDED.rig_verified, "
                "rig_verified_at = EXCLUDED.rig_verified_at, "
                "rig_verified_by = EXCLUDED.rig_verified_by, "
                "last_seen = EXCLUDED.last_seen, stake = EXCLUDED.stake, "
                "warnings = EXCLUDED.warnings, ban_reason = EXCLUDED.ban_reason, "
                "ban = EXCLUDED.ban, max_miners = EXCLUDED.max_miners, "
                "reg_country = EXCLUDED.reg_country, trustscore = EXCLUDED.trustscore, "
                "miner_password = EXCLUDED.miner_password, "
                "version = users.version + 1"
            )
        else:
            query = insert_head + "ON CONFLICT (username) DO NOTHING"
        async with self._database.transaction() as check_connection:
            existing = int(await check_connection.fetchval("SELECT COUNT(*) FROM users") or 0)
        if existing > 0 and not self._overwrite:
            raise RuntimeError(
                "target users table is not empty; rerun with --overwrite to update existing rows"
            )
        seen_emails: set[str] = set()
        expected_balance = Decimal(0)
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM Users"):
                report.read += 1
                transformed = self._transform_user(row, report, seen_emails)
                if transformed is not None:
                    self._valid_usernames.add(str(transformed[0]))
                    expected_balance += transformed[3]
                rows.append(transformed)
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()
        if self._overwrite:
            async with self._database.transaction() as check_connection:
                actual_balance = Decimal(
                    str(
                        await check_connection.fetchval(
                            "SELECT COALESCE(SUM(balance), 0) FROM users"
                        )
                    )
                )
            if actual_balance != expected_balance:
                raise RuntimeError(
                    "users balance mismatch after import: "
                    f"expected {expected_balance}, got {actual_balance}"
                )

    def _transform_user(
        self,
        row: sqlite3.Row,
        report: TableReport,
        seen_emails: set[str],
    ) -> tuple[Any, ...] | None:
        username = _optional_text(row["username"])
        if username is None:
            self._skip(report, "missing username")
            return None
        if (
            len(username) > 64
            or not all(c.isalnum() or c in "_-" for c in username)
            or not username.isascii()
        ):
            self._skip(report, "invalid username")
            return None
        password_hash = _decode_text(row["password"] or "")
        if not password_hash:
            self._skip(report, "missing password")
            return None
        email_value = _optional_text(row["email"])
        email: str | None = None
        if email_value is not None:
            candidate = email_value.strip().lower()
            if "@" not in candidate or len(candidate) > 254:
                self._skip(report, "invalid email")
            elif candidate in seen_emails:
                self._skip(report, "duplicate email")
            else:
                seen_emails.add(candidate)
                email = candidate
        balance = _decimal(row["balance"])
        if balance < 0:
            self._skip(report, "negative balance clamped")
            balance = Decimal(0)
        created = _parse_datetime_text(row["created"]) or LEGACY_EPOCH_CREATED
        verified, verified_at, verified_by = parse_rig_verified(row["rig_verified"])
        ban_value = 1 if _bool_text(row["ban"]) else 0
        return (
            username,
            password_hash,
            email,
            balance,
            created,
            verified,
            verified_at,
            verified_by,
            None,
            _integer(row["stake"]),
            _integer(row["warnings"]),
            _optional_text(row["ban_reason"]) or "None",
            ban_value,
            _integer(row["max_miners"]),
            _optional_text(row["reg_country"]) or "None",
            _integer(row["trustscore"]),
            _parse_miner_password(row["miner_password"]),
        )

    async def sync_blocks(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/foundBlocks.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO blocks (hash, ts, finder, amount) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (hash) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT timestamp, finder, amount, hash FROM Blocks"):
                report.read += 1
                ts = _parse_datetime_text(row["timestamp"])
                block_hash = _optional_text(row["hash"])
                finder = _optional_text(row["finder"])
                if ts is None or block_hash is None or finder is None:
                    self._skip(report, "invalid block row")
                    rows.append(None)
                else:
                    rows.append((block_hash, ts, finder, _decimal(row["amount"])))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_chain_state(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/duino_blockchain.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO chain_state (one_row, blocks, last_block_hash) "
            "VALUES (TRUE,$1,$2) "
            "ON CONFLICT (one_row) DO UPDATE SET "
            "blocks = EXCLUDED.blocks, last_block_hash = EXCLUDED.last_block_hash"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM Server LIMIT 1"):
                report.read += 1
                blocks = _integer(row["blocks"], default=-1)
                last_hash = _optional_text(row["lastBlockHash"])
                if blocks < 0 or last_hash is None:
                    self._skip(report, "invalid chain state")
                    rows.append(None)
                else:
                    rows.append((blocks, last_hash))
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_pools(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/pools_database.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO pools "
            "(identifier, name, url, host, ip, port, status, hidden, cpu, ram, "
            "connections, icon, lastsync, region, type, disabled) "
            "VALUES ($1,$2,NULL,NULL,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14) "
            "ON CONFLICT (identifier) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM PoolList"):
                report.read += 1
                identifier = _optional_text(row["identifier"])
                name = _optional_text(row["name"])
                if identifier is None or name is None:
                    self._skip(report, "invalid pool row")
                    rows.append(None)
                else:
                    port = _integer(row["port"], default=-1)
                    rows.append(
                        (
                            identifier,
                            name,
                            _parse_ip(row["ip"]),
                            port if 0 <= port <= 65535 else None,
                            _optional_text(row["Status"]) or "False",
                            _bool_text(row["hidden"]),
                            float(row["cpu"]) if row["cpu"] is not None else None,
                            float(row["ram"]) if row["ram"] is not None else None,
                            _integer(row["connections"]),
                            _optional_text(row["icon"]) or "fa-server",
                            _epoch_datetime(row["lastsync"]),
                            _optional_text(row["region"]) or "EU",
                            _optional_text(row["type"]) or "Official",
                            _bool_text(row["disabled"]),
                        )
                    )
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_transactions(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/transactions.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO transactions "
            "(ts, username, delta, kind, recipient, memo, tx_hash, ip_addr, "
            "legacy_tx_id, idempotency_key) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,NULL) "
            "ON CONFLICT (legacy_tx_id) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM Transactions"):
                report.read += 1
                transformed = self._transform_transaction(row, report)
                rows.append(transformed)
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    def _transform_transaction(
        self,
        row: sqlite3.Row,
        report: TableReport,
    ) -> tuple[Any, ...] | None:
        ts = _parse_datetime_text(row["timestamp"])
        username = _optional_text(row["username"])
        recipient = _optional_text(
            row["recipient"],
            none_strings=frozenset({"None", ""}),
        )
        legacy_id = _integer(row["id"], default=-1)
        if ts is None or username is None or legacy_id < 0:
            self._skip(report, "invalid transaction row")
            return None
        if username not in self._valid_usernames:
            self._skip(report, "unknown sender")
            return None
        if recipient is not None and recipient not in self._valid_usernames:
            self._skip(report, "unknown recipient")
            return None
        raw_amount = row["amount"]
        amount = _decimal(raw_amount, default=Decimal("-1"))
        if amount < 0:
            self._skip(report, "invalid amount")
            return None
        if recipient is None:
            kind = "reward"
            delta = amount
        else:
            kind = "transfer"
            delta = -amount
        memo = self._sanitize_transaction_memo(
            _optional_text(row["memo"], none_strings=frozenset({"None", ""}))
        )
        return (
            ts,
            username,
            delta,
            kind,
            recipient,
            memo,
            _optional_text(row["hash"]),
            _parse_ip(row["ip_addr"]),
            legacy_id,
        )

    async def sync_alt_accounts(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/alt_accounts.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO alt_accounts (ip_addr, username, changed_at, position) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (ip_addr, username) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            batch: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM alt_accounts"):
                report.read += 1
                ip_text = _parse_ip(row["ip_addr"])
                if ip_text is None:
                    self._skip(report, "invalid alt IP")
                    batch.append(None)
                    continue
                changed = _epoch_datetime(row["change"]) or LEGACY_EPOCH_CREATED
                usernames = [
                    item.strip()
                    for item in (_optional_text(row["usernames"]) or "").split(",")
                    if item.strip()
                ]
                if not usernames:
                    self._skip(report, "empty alt usernames")
                    batch.append(None)
                    continue
                for position, username in enumerate(usernames):
                    batch.append((ip_text, username, changed, position))
                if len(batch) >= self._batch_size:
                    async for count in self._write_table(report, query, batch):
                        yield count
                    batch.clear()
            if batch:
                async for count in self._write_table(report, query, batch):
                    yield count
        finally:
            connection.close()

    async def sync_chain_accounts(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/alt_accounts.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO chain_accounts (address, username) "
            "VALUES ($1,$2) ON CONFLICT (address) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM chain_accounts"):
                report.read += 1
                address = _optional_text(row["address"])
                username = _optional_text(row["username"])
                if address is None or username is None:
                    self._skip(report, "invalid chain account")
                    rows.append(None)
                else:
                    rows.append((address, username))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_gift_cards(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/gift_cards.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO gift_cards (key, ts, username, value) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (key) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM Cards"):
                report.read += 1
                key = _optional_text(row["key"])
                username = _optional_text(row["username"])
                ts = _epoch_datetime(row["timestamp"])
                value = _decimal(row["value"], default=Decimal("-1"))
                if key is None or username is None or ts is None or value < 0:
                    self._skip(report, "invalid gift card")
                    rows.append(None)
                else:
                    rows.append((key, ts, username, value))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_limits(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/limits.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO limits (username, exlimit, last) "
            "VALUES ($1,$2,$3) "
            "ON CONFLICT (username) DO UPDATE "
            "SET exlimit = EXCLUDED.exlimit, last = EXCLUDED.last"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM Limits"):
                report.read += 1
                username = _optional_text(row["username"])
                if username is None:
                    self._skip(report, "missing limit username")
                    rows.append(None)
                else:
                    rows.append(
                        (
                            username,
                            float(row["exlimit"]) if row["exlimit"] is not None else None,
                            _epoch_datetime(row["last"]),
                        )
                    )
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_price_history(self, report: TableReport) -> AsyncIterator[int]:
        relative = "charts/prices.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO price_history (asset, day, day_unix, price) "
            "VALUES ($1,$2,$3,$4) "
            "ON CONFLICT (asset, day) DO UPDATE "
            "SET day_unix = EXCLUDED.day_unix, price = EXCLUDED.price"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            tables = [
                _decode_text(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'prices_%' ORDER BY name"
                )
            ]
            for table_name in tables:
                asset = table_name.removeprefix("prices_")
                if not asset or not all(char.isalnum() or char == "_" for char in asset):
                    self._skip(report, "invalid price table name")
                    continue
                rows: list[tuple[Any, ...] | None] = []
                for row in _rows(
                    connection,
                    f'SELECT day_unix, day, price FROM "{table_name}"',  # noqa: S608 - validated identifier
                ):
                    report.read += 1
                    day = _parse_day(row["day"])
                    day_unix = _integer(row["day_unix"], default=-1)
                    price = _decimal(row["price"], default=Decimal("-1"))
                    if not asset or day is None or day_unix < 0 or price < 0:
                        self._skip(report, "invalid price row")
                        rows.append(None)
                    else:
                        rows.append((asset, day, day_unix, price))
                    if len(rows) >= self._batch_size:
                        async for count in self._write_table(report, query, rows):
                            yield count
                        rows.clear()
                if rows:
                    async for count in self._write_table(report, query, rows):
                        yield count
        finally:
            connection.close()

    async def sync_network_stats(self, report: TableReport) -> AsyncIterator[int]:
        relative = "charts/active_users.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO network_stats "
            "(day, day_unix, registered_users, active_miners, hashrate) "
            "VALUES ($1,$2,$3,$4,$5) "
            "ON CONFLICT (day) DO UPDATE SET "
            "day_unix = EXCLUDED.day_unix, "
            "registered_users = EXCLUDED.registered_users, "
            "active_miners = EXCLUDED.active_miners, "
            "hashrate = EXCLUDED.hashrate"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM data"):
                report.read += 1
                day = _parse_day(row["day"])
                if day is None:
                    self._skip(report, "invalid network day")
                    rows.append(None)
                else:
                    rows.append(
                        (
                            day,
                            _integer(row["day_unix"]),
                            max(0, _integer(row["registeredusers"])),
                            max(0, _integer(row["activeminers"])),
                            _optional_text(row["hashrate"]) or "0",
                        )
                    )
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_balance_history(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/historic_data.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO balance_history (id, username, ts, balance) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (id) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM balance_data"):
                report.read += 1
                legacy_id = _integer(row["id"], default=-1)
                username = _optional_text(row["username"])
                ts = _epoch_datetime(row["timestamp"])
                if legacy_id < 0 or username is None or ts is None:
                    self._skip(report, "invalid balance history row")
                    rows.append(None)
                else:
                    rows.append((legacy_id, username, ts, _decimal(row["balance"])))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_iot_readings(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/iot_data.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO iot_readings (id, username, ts, threadid, name, value) "
            "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (id) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM iot_data"):
                report.read += 1
                legacy_id = _integer(row["id"], default=-1)
                username = _optional_text(row["username"])
                ts = _epoch_datetime(row["timestamp"])
                threadid = _optional_text(row["threadid"])
                name = _optional_text(row["name"])
                value = _decode_text(row["value"]) if row["value"] is not None else None
                if (
                    legacy_id < 0
                    or username is None
                    or ts is None
                    or threadid is None
                    or name is None
                    or value is None
                ):
                    self._skip(report, "invalid iot reading")
                    rows.append(None)
                else:
                    rows.append((legacy_id, username, ts, threadid, name, value))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_ducocube_daily_profits(
        self,
        report: TableReport,
    ) -> AsyncIterator[int]:
        yield_count = self._sync_ducocube_table(
            report,
            table="dailyprofits",
            target="ducocube_daily_profits",
        )
        async for count in yield_count:
            yield count

    async def sync_ducocube_users(self, report: TableReport) -> AsyncIterator[int]:
        yield_count = self._sync_ducocube_table(
            report,
            table="users",
            target="ducocube_users",
        )
        async for count in yield_count:
            yield count

    async def _sync_ducocube_table(
        self,
        report: TableReport,
        *,
        table: str,
        target: str,
    ) -> AsyncIterator[int]:
        relative = "config/ducocube_earnings.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        queries = {
            "dailyprofits": (
                "SELECT username, balance, last_update FROM dailyprofits",
                "INSERT INTO ducocube_daily_profits (username, balance, last_update) "
                "VALUES ($1,$2,$3) "
                "ON CONFLICT (username) DO UPDATE SET "
                "balance = EXCLUDED.balance, last_update = EXCLUDED.last_update",
            ),
            "users": (
                "SELECT username, balance, last_update FROM users",
                "INSERT INTO ducocube_users (username, balance, last_update) "
                "VALUES ($1,$2,$3) "
                "ON CONFLICT (username) DO UPDATE SET "
                "balance = EXCLUDED.balance, last_update = EXCLUDED.last_update",
            ),
        }
        if target not in {"ducocube_daily_profits", "ducocube_users"}:
            raise ValueError(f"unsupported ducocube target: {target}")
        select_query, query = queries[table]
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, select_query):
                report.read += 1
                username = _optional_text(row["username"])
                last_update = _epoch_datetime(row["last_update"])
                if username is None or last_update is None:
                    self._skip(report, "invalid ducocube row")
                    rows.append(None)
                else:
                    rows.append((username, _decimal(row["balance"]), last_update))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_temporary_tokens(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/tempTokens.db"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = (
            "INSERT INTO temporary_tokens (token, username, email, created_at) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (token) DO NOTHING"
        )
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM tmpTokens"):
                report.read += 1
                token = _optional_text(row["token"])
                username = _optional_text(row["username"])
                email = _optional_text(row["email"])
                created = _parse_datetime_text(row["time"])
                if token is None or username is None or email is None or created is None:
                    self._skip(report, "invalid temporary token")
                    rows.append(None)
                else:
                    rows.append((token, username, email.lower(), created))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()

    async def sync_alt_addresses(self, report: TableReport) -> AsyncIterator[int]:
        relative = "config/alt_addresses.sqlite"
        if not self._exists(relative):
            raise FileNotFoundError(relative)
        query = "INSERT INTO alt_addresses (key, value) VALUES ($1,$2) ON CONFLICT (key) DO NOTHING"
        connection = _open_sqlite(self._legacy_dir / relative)
        try:
            rows: list[tuple[Any, ...] | None] = []
            for row in _rows(connection, "SELECT * FROM unnamed"):
                report.read += 1
                key = _optional_text(row["key"])
                value = row["value"]
                if key is None or value is None:
                    self._skip(report, "invalid alt address")
                    rows.append(None)
                else:
                    raw = bytes(value) if isinstance(value, memoryview) else value
                    if not isinstance(raw, bytes):
                        raw = str(raw).encode("utf-8")
                    rows.append((key, raw))
                if len(rows) >= self._batch_size:
                    async for count in self._write_table(report, query, rows):
                        yield count
                    rows.clear()
            if rows:
                async for count in self._write_table(report, query, rows):
                    yield count
        finally:
            connection.close()


def _parse_day(value: object) -> date | None:
    text = _optional_text(value)
    if text is None:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _batches(
    rows: Iterable[tuple[Any, ...] | None],
    batch: list[tuple[Any, ...]],
    batch_size: int,
) -> Iterator[list[tuple[Any, ...]]]:
    for row in rows:
        if row is not None:
            batch.append(row)
        if len(batch) >= batch_size:
            yield batch
            batch = []
    if batch:
        yield batch


def sync_legacy_files(legacy_dir: Path, target_dir: Path) -> TableReport:
    """Validate and atomically publish legacy moderation/notice files."""
    report = TableReport("files")
    candidates = [
        "config/banned.txt",
        "config/jailed.txt",
        "config/whitelisted.txt",
        "config/whitelistedUsernames.txt",
        "config/bans.json",
        "bans.json",
    ]
    noticed_dir = legacy_dir / "config" / "notices"
    if noticed_dir.is_dir():
        for source in sorted(noticed_dir.glob("*.json")):
            candidates.append(source.relative_to(legacy_dir).as_posix())
    seen: set[str] = set()
    for relative in candidates:
        if relative in seen:
            continue
        seen.add(relative)
        source = legacy_dir / relative
        if not source.is_file():
            continue
        report.read += 1
        try:
            content = source.read_text(encoding="utf-8")
            if relative.endswith(".json"):
                json.loads(content)
        except (OSError, ValueError):
            report.skipped += 1
            report.reasons[f"invalid {relative}"] += 1
            continue
        destination = target_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, destination)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise
        report.written += 1
    return report


def build_parser() -> argparse.ArgumentParser:
    """Build the legacy ETL CLI parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.etl",
        description="Import legacy Duino-Coin SQLite data into PostgreSQL.",
    )
    parser.add_argument(
        "--legacy-dir",
        type=Path,
        required=True,
        help="legacy master-server directory containing config/ and charts/",
    )
    parser.add_argument(
        "--tables",
        default=None,
        help="optional comma-separated table subset (default: all)",
    )
    parser.add_argument(
        "--files-dir",
        type=Path,
        default=None,
        help="optional output directory to publish legacy text/JSON moderation files",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help="rows per executemany batch",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="update existing users instead of refusing to import into a non-empty database",
    )
    return parser


def _print_report(report: EtlReport) -> None:
    for name, table in report.tables.items():
        status = f"ERROR: {table.error}" if table.error else "ok"
        reasons = ", ".join(f"{reason}={count}" for reason, count in table.reasons.most_common())
        print(
            f"{name}\tread={table.read}\twritten={table.written}\t"
            f"skipped={table.skipped}\t{status}" + (f"\t({reasons})" if reasons else "")
        )


async def run_etl_worker(args: argparse.Namespace) -> int:
    """Connect to PostgreSQL and run the legacy import."""
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        etl = LegacyEtl(
            database,
            args.legacy_dir,
            batch_size=args.batch_size,
            overwrite=bool(getattr(args, "overwrite", False)),
        )
        tables = (
            [item.strip() for item in args.tables.split(",") if item.strip()]
            if args.tables
            else None
        )
        report = await etl.run(tables)
        if args.files_dir is not None:
            report.tables["files"] = sync_legacy_files(
                args.legacy_dir,
                args.files_dir,
            )
        _print_report(report)
        return 1 if any(table.error for table in report.tables.values()) else 0
    finally:
        await database.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the legacy ETL."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.batch_size <= 0:
        parser.error("--batch-size must be positive")
    if not args.legacy_dir.is_dir():
        parser.error("--legacy-dir must be an existing directory")
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(run_etl_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
