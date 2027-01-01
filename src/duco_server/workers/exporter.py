"""Materializes SQLite read-models for the REST API."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextlib import suppress as contextlib_suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

import psutil

from duco_server.config import get_admin_settings
from duco_server.infra.db import Database
from duco_server.infra.repos.alts import AltsRepository, LegacyAltAccountRow
from duco_server.infra.repos.blocks import (
    BlockExportRow,
    BlocksRepository,
    ChainState,
)
from duco_server.infra.repos.legacy_read_models import (
    GiftCardRow,
    LegacyReadModelRepository,
    LimitRow,
    NetworkStatRow,
)
from duco_server.infra.repos.miner_sessions import MinerSessionRepository, MinerSnapshot
from duco_server.infra.repos.pools import PoolExportRow, PoolsRepository
from duco_server.infra.repos.prices import PriceHistoryRow, PriceRepository
from duco_server.infra.repos.transactions import (
    TransactionExportRow,
    TransactionRepository,
)
from duco_server.infra.repos.users import (
    BalanceExportRow,
    LegacyUserRow,
    UserApiStats,
    UserRepository,
)

logger = logging.getLogger(__name__)

DEFAULT_EXPORT_INTERVAL_SECONDS: Final = 10.0
SQLITE_TIMEOUT_SECONDS: Final = 30.0
MINERAPI_FILENAME: Final = "minerapi.db"
TRANSACTIONS_FILENAME: Final = "transactions.db"
POOLS_FILENAME: Final = "pools_database.db"
FOUND_BLOCKS_FILENAME: Final = "foundBlocks.json"
BALANCES_FILENAME: Final = "balances.json"
TRANSACTIONS_JSON_FILENAME: Final = "transactions.json"
TRANSACTIONS_WATERMARK_FILENAME: Final = "transactions.watermark"
TRANSACTIONS_SCHEMA_VERSION: Final = "redacted_v2"
BANNED_FILENAME: Final = "banned.txt"
JAILED_FILENAME: Final = "jailed.json"
NOTICES_DIRNAME: Final = "notices"
API_JSON_FILENAME: Final = "api.json"
PRICES_JSON_FILENAME: Final = "prices.json"
LEGACY_PRICE_KEYS: Final = (
    "xmg",
    "bch",
    "trx",
    "nano",
    "sunswap",
    "nodes",
    "furim",
    "pancake",
    "sushi",
    "max",
)
MINER_DISTRIBUTION_KEYS: Final = (
    "GPU",
    "CPU",
    "RPi",
    "Phone",
    "Web",
    "ESP32",
    "ESP8266",
    "Arduino",
    "Other",
)


@dataclass(frozen=True, slots=True)
class SystemStats:
    """Host utilization embedded in `api.json`."""

    cpu_percent: float
    ram_percent: float


def read_system_stats() -> SystemStats:
    """Sample current host CPU and RAM utilization percentages."""
    cpu = round(float(psutil.cpu_percent(interval=0.1)), 1)
    ram = round(float(psutil.virtual_memory().percent), 1)
    return SystemStats(cpu_percent=cpu, ram_percent=ram)


def read_pool_rewards_difficulty(path: Path | None) -> int:
    """Read `NET.difficulty` from the legacy poolrewards JSON when available."""
    if path is None:
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        logger.warning("failed to read pool rewards file %s: %s", path, exc)
        return 0
    if not isinstance(raw, dict):
        return 0
    net = raw.get("NET")
    if not isinstance(net, dict):
        return 0
    difficulty = net.get("difficulty")
    if isinstance(difficulty, bool) or not isinstance(difficulty, (int, float)):
        return 0
    if difficulty < 0:
        return 0
    return int(difficulty)


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Row counts written by one exporter cycle."""

    miners: int
    transactions: int
    pools: int
    blocks: int = 0
    balances: int = 0
    banned: int = 0
    jailed: int = 0
    notices: int = 0


def _url_secret(url: str) -> str:
    from urllib.parse import unquote, urlsplit

    password = urlsplit(url).password
    return "" if password is None else unquote(password)


def _pseudonym(value: str, key: str = "") -> str:
    """Stable keyed pseudonym for redacted legacy export fields."""
    if key:
        return hmac.new(key.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _chmod_private(path: Path, mode: int = 0o600) -> None:
    with contextlib_suppress(OSError):
        os.chmod(path, mode)


@contextmanager
def _write_transaction(
    path: Path,
    *,
    mode: int = 0o600,
) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        path,
        timeout=SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
    )
    try:
        _chmod_private(path, mode)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        _chmod_private(Path(f"{path}-wal"), mode)
        _chmod_private(Path(f"{path}-shm"), mode)
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except Exception:
            connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")
    finally:
        connection.close()
        _chmod_private(Path(f"{path}-wal"), mode)
        _chmod_private(Path(f"{path}-shm"), mode)


def write_minerapi_db(path: Path, rows: Sequence[MinerSnapshot]) -> int:
    """Atomically replace the legacy `Miners` snapshot table."""
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS Miners")
        connection.execute(
            "CREATE TABLE Miners ("
            "threadid TEXT PRIMARY KEY, username TEXT, hashrate REAL, "
            "sharetime REAL, accepted INTEGER, rejected INTEGER, diff INTEGER, "
            "software TEXT, identifier TEXT, algorithm TEXT, pool TEXT, "
            "walletid TEXT, threads INTEGER, kolkaid INTEGER, ping INTEGER, "
            "iot TEXT, sharerate INTEGER)"
        )
        connection.executemany(
            "INSERT INTO Miners (threadid, username, hashrate, sharetime, "
            "accepted, rejected, diff, software, identifier, algorithm, pool, "
            "walletid, threads, kolkaid, ping, iot, sharerate) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row.threadid,
                    row.username,
                    row.hashrate,
                    row.sharetime if row.sharetime is not None else 0.0,
                    row.accepted,
                    row.rejected,
                    row.diff if row.diff is not None else 0,
                    row.software,
                    row.identifier,
                    row.algorithm,
                    row.pool,
                    row.walletid,
                    row.threads,
                    row.kolkaid if row.kolkaid is not None else 0,
                    row.ping,
                    row.iot,
                    row.sharerate if row.sharerate is not None else 0,
                )
                for row in rows
            ],
        )
    return len(rows)


def write_transactions_db(
    path: Path,
    rows: Sequence[TransactionExportRow],
    *,
    append: bool = False,
) -> int:
    """Atomically write the legacy `Transactions` table, optionally appending new rows."""
    with _write_transaction(path) as connection:
        if not append:
            connection.execute("DROP TABLE IF EXISTS Transactions")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS Transactions ("
            "timestamp TEXT, username TEXT, recipient TEXT, amount REAL, "
            "hash TEXT, memo TEXT, id INTEGER PRIMARY KEY, ip_addr TEXT)"
        )
        connection.execute("CREATE TABLE IF NOT EXISTS Meta (key TEXT PRIMARY KEY, value TEXT)")
        connection.executemany(
            "INSERT OR REPLACE INTO Transactions "
            "(timestamp, username, recipient, amount, hash, memo, id, ip_addr) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    datetime.fromtimestamp(row.timestamp, tz=UTC).strftime("%d/%m/%Y %H:%M:%S"),
                    row.username,
                    row.recipient,
                    row.amount,
                    row.tx_hash,
                    row.memo,
                    row.id,
                    None,
                )
                for row in rows
            ],
        )
        connection.execute(
            "INSERT OR REPLACE INTO Meta (key, value) VALUES ('schema', ?)",
            (TRANSACTIONS_SCHEMA_VERSION,),
        )
    return len(rows)


def write_pools_db(path: Path, rows: Sequence[PoolExportRow]) -> int:
    """Atomically replace the legacy `PoolList` table."""
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS PoolList")
        connection.execute(
            "CREATE TABLE PoolList ("
            "identifier TEXT PRIMARY KEY, name TEXT, ip TEXT, port INTEGER, "
            "Status TEXT, hidden INTEGER, cpu REAL, ram REAL, connections INTEGER, "
            "icon TEXT, lastsync INTEGER, region TEXT, type TEXT, "
            "disabled INTEGER, url TEXT)"
        )
        connection.executemany(
            "INSERT INTO PoolList (identifier, name, ip, port, Status, hidden, "
            "cpu, ram, connections, icon, lastsync, region, type, disabled, url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row.identifier,
                    row.name,
                    row.ip,
                    row.port,
                    row.status,
                    int(row.hidden),
                    row.cpu,
                    row.ram,
                    row.connections,
                    row.icon,
                    row.lastsync,
                    row.region,
                    row.pool_type,
                    int(row.disabled),
                    row.url,
                )
                for row in rows
            ],
        )
    return len(rows)


def _format_legacy_datetime(value: datetime) -> tuple[str, str]:
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return aware.strftime("%d/%m/%Y"), aware.strftime("%H:%M:%S")


def build_found_blocks_json(rows: Sequence[BlockExportRow]) -> dict[str, object]:
    """Build the legacy hash-keyed `foundBlocks.json` payload."""
    payload: dict[str, object] = {}
    for row in rows:
        date_text, time_text = _format_legacy_datetime(row.ts)
        payload[row.hash] = {
            "Date": date_text,
            "Time": time_text,
            "Finder": row.finder,
            "Amount generated": float(row.amount),
        }
    return payload


def build_balances_json(rows: Sequence[BalanceExportRow]) -> dict[str, str]:
    """Build the legacy username-keyed `balances.json` payload."""
    return {row.username: f"{round(float(row.balance), 8)} DUCO" for row in rows if row.balance > 0}


def build_transactions_json(
    rows: Sequence[TransactionExportRow],
) -> dict[str, object]:
    """Build the legacy hash-keyed `transactions.json` payload."""
    payload: dict[str, object] = {}
    for row in rows:
        timestamp = datetime.fromtimestamp(row.timestamp, UTC)
        date_text, time_text = _format_legacy_datetime(timestamp)
        key = row.tx_hash or str(row.id)
        payload[key] = {
            "Date": date_text,
            "Time": time_text,
            "Sender": row.username,
            "Recipient": row.recipient or "",
            "Amount": float(row.amount),
        }
    return payload


def build_prices_json(prices: Mapping[str, Decimal]) -> dict[str, float]:
    """Build the rounded legacy `config/prices.json` asset mapping."""
    payload: dict[str, float] = {key: 0.0 for key in LEGACY_PRICE_KEYS}
    for asset, price in prices.items():
        payload[asset] = round(float(price), 6)
    if "max" not in prices:
        payload["max"] = round(
            max((value for key, value in payload.items() if key != "max"), default=0.0),
            6,
        )
    return dict(sorted(payload.items()))


def _scientific_prefix(
    symbol: str,
    value: float,
    accuracy: int,
    *,
    giga: bool = False,
) -> str:
    if value >= 900_000_000_000 and giga:
        prefix = " T"
        value /= 1_000_000_000_000
    elif value >= 900_000_000 and giga:
        prefix = " G"
        value /= 1_000_000_000
    elif value >= 900_000:
        prefix = " M"
        value /= 1_000_000
    elif value >= 900:
        prefix = " k"
        value /= 1000
    else:
        prefix = " "
    return f"{round(value, accuracy)}{prefix}{symbol}"


def _classify_miner(miner: MinerSnapshot) -> tuple[str, float]:
    software = (miner.software or "").upper()
    identifier = (miner.identifier or "").upper()
    if "AVR" in software or "I2C" in software or "ARDUINO" in software:
        return "Arduino", 0.2
    if "ESP32" in software:
        return "ESP32", 0.4
    if "ESP8266" in software:
        return "ESP8266", 0.5
    if "WEB" in software:
        return "Web", 1.0
    if "OPENCL" in software or "GPU" in software:
        return "GPU", 50.0
    if "ANDROID" in software or "PHONE" in software or "ROUTER" in software:
        return "Phone", 0.25
    if "PC" in software or "NONCE" in software or "DOCKER" in software:
        if "RASPBERRY" in identifier or "PI" in identifier:
            return "RPi", 1.75
        return "CPU", 6.25
    return "Other", 0.0


def _server_version_value(value: str) -> float | str:
    try:
        return float(value)
    except ValueError:
        return value


def build_api_json(
    *,
    server_version: str,
    now: datetime,
    miners: Sequence[MinerSnapshot],
    prices: Mapping[str, Decimal],
    stats: UserApiStats,
    chain_state: ChainState,
    banned: Sequence[str],
    jailed: Sequence[str] = (),
    cpu_usage: float = 0.0,
    ram_usage: float = 0.0,
    current_difficulty: int = 0,
) -> dict[str, object]:
    """Build the aggregated legacy `api.json` server-status payload."""
    price_payload = build_prices_json(prices)
    banned_set = set(banned)
    distribution: dict[str, int] = {key: 0 for key in MINER_DISTRIBUTION_KEYS}
    ducos1_hashrate = 0.0
    xxhash_hashrate = 0.0
    fast_miners_hashrate = 0.0
    net_wattage = 0.0
    active_miners = 0
    for miner in miners:
        if miner.username in banned_set:
            continue
        active_miners += 1
        if miner.hashrate > 30_000_000:
            fast_miners_hashrate += miner.hashrate
        elif (miner.algorithm or "").upper() == "DUCO-S1":
            ducos1_hashrate += miner.hashrate
        else:
            xxhash_hashrate += miner.hashrate
        category, wattage = _classify_miner(miner)
        distribution[category] += 1
        net_wattage += wattage
    distribution["All"] = sum(distribution.values())
    aware_now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    leaders = [f"{round(float(row.balance), 20)} DUCO - {row.username}" for row in stats.richest]
    return {
        "Duino-Coin Server API": "github.com/revoxhere/duino-coin",
        "Server version": _server_version_value(server_version),
        "Active connections": active_miners,
        "Open threads": active_miners,
        "Server CPU usage": round(cpu_usage, 1),
        "Server RAM usage": round(ram_usage, 1),
        "Last update": aware_now.strftime("%d/%m/%Y %H:%M:%S (UTC)"),
        "Last sync": int(aware_now.timestamp()),
        "Net energy usage": _scientific_prefix("W", net_wattage, 2),
        "Pool hashrate": _scientific_prefix("H/s", ducos1_hashrate, 3, giga=True),
        "DUCO-S1 hashrate": _scientific_prefix(
            "H/s",
            ducos1_hashrate,
            3,
            giga=True,
        ),
        "XXHASH hashrate": _scientific_prefix(
            "H/s",
            xxhash_hashrate,
            1,
            giga=True,
        ),
        "Fast miners hashrate": _scientific_prefix(
            "H/s",
            fast_miners_hashrate,
            3,
            giga=True,
        ),
        "Duco price": price_payload["max"],
        "Duco price XMG": price_payload["xmg"],
        "Duco price BCH": price_payload["bch"],
        "Duco price TRX": price_payload["trx"],
        "Duco price NANO": price_payload["nano"],
        "Duco Node-S price": price_payload["nodes"],
        "Duco Furim price": price_payload["furim"],
        "Duco SunSwap price": price_payload["sunswap"],
        "Duco PancakeSwap price": price_payload["pancake"],
        "Duco SushiSwap price": price_payload["sushi"],
        "Duco UbeSwap price": price_payload.get("ubeswap", 0.0),
        "Registered users": stats.registered_users,
        "All-time mined DUCO": float(stats.total_balance),
        "Current difficulty": current_difficulty,
        "Mined blocks": chain_state.blocks,
        "Last block hash": chain_state.last_block_hash,
        "Kolka": {"Jailed": len(jailed), "Banned": len(banned)},
        "Miner distribution": distribution,
        "Top 10 richest miners": leaders,
    }


def _legacy_rig_value(row: LegacyUserRow) -> str:
    if row.rig_verified:
        timestamp = row.rig_verified_at.timestamp() if row.rig_verified_at else 0
        return f"yes@{timestamp}@{row.rig_verified_by or 'admin'}"
    if row.rig_verified_at is not None or row.rig_verified_by is not None:
        timestamp = row.rig_verified_at.timestamp() if row.rig_verified_at else 0
        return f"no@{timestamp}@{row.rig_verified_by or 'admin'}"
    return "No"


def _legacy_created(value: datetime) -> str:
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return aware.strftime("%d/%m/%Y %H:%M:%S")


def _legacy_epoch(value: datetime | None) -> int | None:
    if value is None:
        return None
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return int(aware.timestamp())


def write_legacy_users_db(path: Path, rows: Sequence[LegacyUserRow]) -> int:
    """Materialize legacy `config/crypto_database.db :: Users` without credentials."""
    # Password hashes and legacy miner PINs must not leave PostgreSQL in an SQLite snapshot.
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS Users")
        connection.execute(
            "CREATE TABLE Users ("
            "username TEXT, password TEXT, email TEXT, balance REAL, created TEXT, "
            "rig_verified TEXT, miner_password INTEGER, stake INTEGER, warnings INTEGER, "
            "trustscore INTEGER, reg_country TEXT, ban_reason TEXT, ban INTEGER, "
            "max_miners INTEGER)"
        )
        connection.executemany(
            "INSERT INTO Users (username, password, email, balance, created, "
            "rig_verified, miner_password, stake, warnings, trustscore, reg_country, "
            "ban_reason, ban, max_miners) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row.username,
                    "!locked!",
                    row.email,
                    float(row.balance),
                    _legacy_created(row.created_at),
                    _legacy_rig_value(row),
                    None,
                    row.stake,
                    row.warnings,
                    row.trustscore,
                    row.reg_country,
                    row.ban_reason,
                    row.ban,
                    row.max_miners,
                )
                for row in rows
            ],
        )
    return len(rows)


def write_gift_cards_db(
    path: Path,
    rows: Sequence[GiftCardRow],
    *,
    preserve_keys: bool = False,
    pseudonym_key: str = "",
) -> int:
    """Materialize legacy `config/gift_cards.db :: Cards`."""
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS Cards")
        connection.execute(
            "CREATE TABLE Cards (timestamp REAL, username TEXT, value REAL, key TEXT UNIQUE)"
        )
        connection.executemany(
            "INSERT INTO Cards (timestamp, username, value, key) VALUES (?, ?, ?, ?)",
            [
                (
                    _legacy_epoch(row.ts),
                    row.username,
                    float(row.value),
                    row.key if preserve_keys else _pseudonym(row.key, pseudonym_key),
                )
                for row in rows
            ],
        )
    return len(rows)


def write_limits_db(path: Path, rows: Sequence[LimitRow]) -> int:
    """Materialize legacy `config/limits.db :: Limits`."""
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS Limits")
        connection.execute("CREATE TABLE Limits (username TEXT, exlimit REAL, last REAL)")
        connection.executemany(
            "INSERT INTO Limits (username, exlimit, last) VALUES (?, ?, ?)",
            [
                (
                    row.username,
                    row.exlimit,
                    _legacy_epoch(row.last),
                )
                for row in rows
            ],
        )
    return len(rows)


def write_alt_accounts_db(
    path: Path,
    alt_rows: Sequence[LegacyAltAccountRow],
    chain_rows: Sequence[tuple[str, str]],
    *,
    preserve_ips: bool = False,
    pseudonym_key: str = "",
) -> int:
    """Materialize legacy `config/alt_accounts.db` tables."""
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS alt_accounts")
        connection.execute(
            "CREATE TABLE alt_accounts (ip_addr TEXT UNIQUE, usernames TEXT, "
            "change INTEGER DEFAULT 1718727556)"
        )
        connection.execute("DROP TABLE IF EXISTS chain_accounts")
        connection.execute("CREATE TABLE chain_accounts (address TEXT, username TEXT)")
        connection.executemany(
            "INSERT INTO alt_accounts (ip_addr, usernames, change) VALUES (?, ?, ?)",
            [
                (
                    row.ip_addr if preserve_ips else _pseudonym(row.ip_addr, pseudonym_key)[:32],
                    row.usernames,
                    _legacy_epoch(row.changed_at) or 1718727556,
                )
                for row in alt_rows
            ],
        )
        connection.executemany(
            "INSERT INTO chain_accounts (address, username) VALUES (?, ?)",
            list(chain_rows),
        )
    return len(alt_rows) + len(chain_rows)


def write_prices_db(path: Path, rows: Sequence[PriceHistoryRow]) -> int:
    """Materialize legacy `charts/prices.db` with one table per asset."""
    grouped: dict[str, list[PriceHistoryRow]] = {}
    for row in rows:
        if not row.asset or not all(char.isalnum() or char == "_" for char in row.asset):
            logger.warning("skipping invalid price asset %r", row.asset)
            continue
        grouped.setdefault(row.asset, []).append(row)
    with _write_transaction(path, mode=0o644) as connection:
        existing = [
            str(item[0])
            for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'prices_%'"
            )
        ]
        for table_name in existing:
            if all(char.isalnum() or char == "_" for char in table_name):
                connection.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        for asset, asset_rows in grouped.items():
            connection.execute(
                f'CREATE TABLE "prices_{asset}" '
                '("day_unix" INT UNIQUE, "day" TEXT UNIQUE, "price" REAL)'
            )
            connection.executemany(
                f'INSERT INTO "prices_{asset}" (day_unix, day, price) '  # noqa: S608
                "VALUES (?, ?, ?)",
                [
                    (
                        row.day_unix,
                        row.day.strftime("%Y-%m-%d")
                        if hasattr(row.day, "strftime")
                        else str(row.day),
                        float(row.price),
                    )
                    for row in asset_rows
                ],
            )
    return sum(len(items) for items in grouped.values())


def write_active_users_db(path: Path, rows: Sequence[NetworkStatRow]) -> int:
    """Materialize legacy `charts/active_users.db :: data`."""
    with _write_transaction(path, mode=0o644) as connection:
        connection.execute("DROP TABLE IF EXISTS data")
        connection.execute(
            "CREATE TABLE data (day_unix INTEGER UNIQUE, day TEXT UNIQUE, "
            "registeredusers INTEGER, activeminers INTEGER, hashrate TEXT)"
        )
        connection.executemany(
            "INSERT INTO data (day_unix, day, registeredusers, activeminers, hashrate) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    row.day_unix,
                    row.day.strftime("%Y-%m-%d") if hasattr(row.day, "strftime") else str(row.day),
                    row.registered_users,
                    row.active_miners,
                    row.hashrate,
                )
                for row in rows
            ],
        )
    return len(rows)


def _transactions_schema_current(path: Path) -> bool:
    """Return whether an existing export carries the current redaction schema marker."""
    if not path.is_file():
        return False
    try:
        connection = sqlite3.connect(path, timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            row = connection.execute("SELECT value FROM Meta WHERE key = 'schema'").fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return row is not None and str(row[0]) == TRANSACTIONS_SCHEMA_VERSION


def _read_watermark(path: Path) -> int | None:
    try:
        value = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return value if value >= 0 else None


def _write_watermark(path: Path, value: int) -> None:
    _atomic_write_text(path, str(value), mode=0o600)


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        _chmod_private(path, mode)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def write_json_atomic(path: Path, payload: object, *, mode: int = 0o600) -> None:
    """Write a JSON feed through a temporary file and atomic replace."""
    _atomic_write_text(
        path,
        json.dumps(payload, indent=2, ensure_ascii=False),
        mode=mode,
    )


def write_banned_txt(
    path: Path,
    usernames: Sequence[str],
    *,
    mode: int = 0o600,
) -> None:
    """Write the legacy newline-separated `banned.txt` moderation list."""
    _atomic_write_text(path, "".join(f"{username}\n" for username in usernames), mode=mode)


def read_jailed_usernames(path: Path) -> tuple[str, ...]:
    """Read unique non-empty jailed usernames from the legacy text file."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ()
    usernames: list[str] = []
    seen: set[str] = set()
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#") or value in seen:
            continue
        usernames.append(value)
        seen.add(value)
    return tuple(usernames)


def sync_notices(source_dir: Path, target_dir: Path) -> int:
    """Validate JSON notices in source_dir and atomically publish them to target_dir."""
    if not source_dir.exists():
        logger.warning("notices source directory %s does not exist", source_dir)
        return 0
    written = 0
    for source in sorted(source_dir.glob("*.json")):
        if not source.is_file():
            continue
        try:
            text = source.read_text(encoding="utf-8")
            json.loads(text)
        except (OSError, ValueError) as exc:
            logger.warning("skipping invalid notice %s: %s", source, exc)
            continue
        _atomic_write_text(target_dir / source.name, text, mode=0o644)
        written += 1
    return written


@dataclass(frozen=True, slots=True)
class ExporterWorker:
    """Periodically materialize PostgreSQL state into legacy REST read-models."""

    miners: MinerSessionRepository
    transactions: TransactionRepository
    pools: PoolsRepository
    blocks: BlocksRepository
    users: UserRepository
    prices: PriceRepository
    alts: AltsRepository
    legacy: LegacyReadModelRepository
    output_dir: Path = Path("config")
    public_dir: Path = Path(".")
    jailed_file: Path = Path("config/jailed.txt")
    notices_source_dir: Path | None = None
    pool_rewards_file: Path | None = Path("config/poolrewards.json")
    server_version: str = "2.0.0"
    interval_seconds: float = DEFAULT_EXPORT_INTERVAL_SECONDS
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    legacy_compat: bool = False
    pseudonym_key: str = ""

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0:
            raise ValueError("exporter interval must be positive")

    async def run_once(self) -> ExportResult | None:
        """Write all read-model snapshots and public feeds, returning None on failure."""
        try:
            now = self.clock()
            miner_rows = await self.miners.list_active(now=now)
            transactions_path = self.output_dir / TRANSACTIONS_FILENAME
            watermark_path = self.output_dir / TRANSACTIONS_WATERMARK_FILENAME
            schema_current = await asyncio.to_thread(
                _transactions_schema_current,
                transactions_path,
            )
            db_exists = transactions_path.is_file()
            needs_rebuild = db_exists and not schema_current
            stored_watermark = (
                await asyncio.to_thread(_read_watermark, watermark_path)
                if db_exists and schema_current
                else None
            )
            last_transaction_id = (
                0 if needs_rebuild or stored_watermark is None else stored_watermark
            )
            export_after = getattr(self.transactions, "list_for_export_after", None)
            if last_transaction_id > 0 and callable(export_after):
                transaction_rows = await export_after(last_transaction_id)
            else:
                all_transaction_rows = await self.transactions.list_for_export()
                transaction_rows = (
                    all_transaction_rows
                    if last_transaction_id == 0
                    else tuple(row for row in all_transaction_rows if row.id > last_transaction_id)
                )
            pool_rows = await self.pools.list_for_export()
            block_rows = await self.blocks.list_for_export()
            balance_rows = await self.users.list_balances_for_export()
            banned_rows = await self.users.list_banned_usernames()
            user_stats = await self.users.get_api_stats()
            chain_state = await self.blocks.get_chain_state()
            price_rows = await self.prices.latest_prices()
            legacy_users = await self.users.list_for_legacy_read_model()
            legacy_alts = await self.alts.list_legacy_alt_accounts()
            legacy_chains = await self.alts.list_chain_accounts()
            price_history = await self.prices.list_history()
            gift_cards = await self.legacy.list_gift_cards()
            limits = await self.legacy.list_limits()
            network_stats = await self.legacy.list_network_stats()
            jailed_rows = await asyncio.to_thread(read_jailed_usernames, self.jailed_file)
            system_stats = await asyncio.to_thread(read_system_stats)
            current_difficulty = await asyncio.to_thread(
                read_pool_rewards_difficulty,
                self.pool_rewards_file,
            )
            directory = self.output_dir
            public = self.public_dir
            notices_written = 0
            if self.notices_source_dir is not None:
                notices_written = await asyncio.to_thread(
                    sync_notices,
                    self.notices_source_dir,
                    directory / NOTICES_DIRNAME,
                )
            await asyncio.to_thread(
                write_minerapi_db,
                directory / MINERAPI_FILENAME,
                miner_rows,
            )
            await asyncio.to_thread(
                write_transactions_db,
                transactions_path,
                transaction_rows,
                append=last_transaction_id > 0 and not needs_rebuild,
            )
            await asyncio.to_thread(
                write_pools_db,
                directory / POOLS_FILENAME,
                pool_rows,
            )
            await asyncio.to_thread(
                write_legacy_users_db,
                directory / "crypto_database.db",
                legacy_users,
            )
            await asyncio.to_thread(
                write_gift_cards_db,
                directory / "gift_cards.db",
                gift_cards,
                preserve_keys=self.legacy_compat,
                pseudonym_key=self.pseudonym_key,
            )
            await asyncio.to_thread(
                write_limits_db,
                directory / "limits.db",
                limits,
            )
            await asyncio.to_thread(
                write_alt_accounts_db,
                directory / "alt_accounts.db",
                legacy_alts,
                legacy_chains,
                preserve_ips=self.legacy_compat,
                pseudonym_key=self.pseudonym_key,
            )
            charts_dir = public / "charts"
            await asyncio.to_thread(
                write_prices_db,
                charts_dir / "prices.db",
                price_history,
            )
            await asyncio.to_thread(
                write_active_users_db,
                charts_dir / "active_users.db",
                network_stats,
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / FOUND_BLOCKS_FILENAME,
                build_found_blocks_json(block_rows),
                mode=0o644,
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / BALANCES_FILENAME,
                build_balances_json(balance_rows),
                mode=0o644,
            )
            tx_json_path = public / TRANSACTIONS_JSON_FILENAME
            existing_tx_json: dict[str, object] = {}
            existing_tx_json_loaded = False
            if last_transaction_id > 0 and tx_json_path.is_file():
                try:
                    loaded = json.loads(tx_json_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing_tx_json = loaded
                        existing_tx_json_loaded = True
                except (OSError, ValueError):
                    existing_tx_json_loaded = False
            watermark_next = max(
                (row.id for row in transaction_rows),
                default=last_transaction_id,
            )
            if last_transaction_id > 0 and not existing_tx_json_loaded:
                full_transaction_rows = await self.transactions.list_for_export()
                existing_tx_json = build_transactions_json(full_transaction_rows)
                watermark_next = max(
                    (row.id for row in full_transaction_rows),
                    default=last_transaction_id,
                )
            else:
                existing_tx_json.update(build_transactions_json(transaction_rows))
            await asyncio.to_thread(
                write_json_atomic,
                tx_json_path,
                existing_tx_json,
                mode=0o644,
            )
            await asyncio.to_thread(_write_watermark, watermark_path, watermark_next)
            await asyncio.to_thread(
                write_banned_txt,
                public / BANNED_FILENAME,
                banned_rows,
                mode=0o644,
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / JAILED_FILENAME,
                list(jailed_rows),
                mode=0o644,
            )
            await asyncio.to_thread(
                write_json_atomic,
                directory / PRICES_JSON_FILENAME,
                build_prices_json(price_rows),
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / API_JSON_FILENAME,
                build_api_json(
                    server_version=self.server_version,
                    now=now,
                    miners=miner_rows,
                    prices=price_rows,
                    stats=user_stats,
                    chain_state=chain_state,
                    banned=banned_rows,
                    jailed=jailed_rows,
                    cpu_usage=system_stats.cpu_percent,
                    ram_usage=system_stats.ram_percent,
                    current_difficulty=current_difficulty,
                ),
                mode=0o644,
            )
        except Exception:
            logger.exception("failed to export REST API read-models")
            return None
        result = ExportResult(
            miners=len(miner_rows),
            transactions=len(transaction_rows),
            pools=len(pool_rows),
            blocks=len(block_rows),
            balances=len(balance_rows),
            banned=len(banned_rows),
            jailed=len(jailed_rows),
            notices=notices_written,
        )
        logger.info(
            "exported %d miners, %d transactions, %d pools, %d blocks, "
            "%d balances, %d banned and %d jailed usernames, %d notices",
            result.miners,
            result.transactions,
            result.pools,
            result.blocks,
            result.balances,
            result.banned,
            result.jailed,
            result.notices,
        )
        return result

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Export read-models until the stop event is set."""
        stop = stop_event or asyncio.Event()
        while not stop.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                continue


def build_parser() -> argparse.ArgumentParser:
    """Build the exporter argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.exporter",
        description="Materialize legacy SQLite read-models and public JSON feeds for the REST API.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run a single export cycle and exit",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_EXPORT_INTERVAL_SECONDS,
        help="seconds between export cycles in continuous mode",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("config"),
        help=(
            "directory where minerapi.db, transactions.db, pools_database.db "
            "and prices.json are written"
        ),
    )
    parser.add_argument(
        "--public-dir",
        type=Path,
        default=Path("."),
        help=(
            "directory where api.json, jailed.json, foundBlocks.json, balances.json, "
            "transactions.json and banned.txt are written"
        ),
    )
    parser.add_argument(
        "--jailed-file",
        type=Path,
        default=Path("config/jailed.txt"),
        help="legacy newline-separated jailed usernames file",
    )
    parser.add_argument(
        "--notices-dir",
        type=Path,
        default=None,
        help="optional source directory of JSON notices published to <output-dir>/notices",
    )
    parser.add_argument(
        "--pool-rewards-file",
        type=Path,
        default=Path("config/poolrewards.json"),
        help="legacy poolrewards.json used for api.json Current difficulty",
    )
    return parser


async def run_exporter_worker(args: argparse.Namespace) -> int:
    """Connect to PostgreSQL and run one export cycle or the continuous loop."""
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        worker = ExporterWorker(
            miners=MinerSessionRepository(database),
            transactions=TransactionRepository(database),
            pools=PoolsRepository(database),
            blocks=BlocksRepository(database),
            users=UserRepository(database),
            prices=PriceRepository(database),
            alts=AltsRepository(database),
            legacy=LegacyReadModelRepository(database),
            output_dir=args.output_dir,
            public_dir=args.public_dir,
            jailed_file=args.jailed_file,
            notices_source_dir=args.notices_dir,
            pool_rewards_file=args.pool_rewards_file,
            server_version=settings.server_ver,
            interval_seconds=args.interval,
            legacy_compat=settings.exporter_legacy_compat,
            pseudonym_key=_url_secret(settings.database_url),
        )
        from duco_server.infra.redis import create_redis_client

        redis = create_redis_client(settings.redis_url)
        lock_key = "duco:exporter:lock"
        lock_ttl = 600

        async def run_locked() -> bool:
            token = str(now_utc())
            acquired = await redis.set(lock_key, token, nx=True, ex=lock_ttl)
            if not acquired:
                return False
            try:
                return await worker.run_once() is not None
            finally:
                try:
                    current = await redis.get(lock_key)
                    if current == token:
                        await redis.delete(lock_key)
                except Exception:
                    logger.warning("failed to release exporter lock", exc_info=True)

        try:
            if args.once:
                return 0 if await run_locked() else 1
            while True:
                await run_locked()
                await asyncio.sleep(args.interval)
        finally:
            await redis.aclose()
    finally:
        await database.close()


def now_utc() -> datetime:
    return datetime.now(UTC)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the read-model exporter."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(run_exporter_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
