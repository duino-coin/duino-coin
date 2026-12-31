"""Materializes SQLite read-models for the REST API."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

import psutil

from duco_server.config import get_admin_settings
from duco_server.infra.db import Database
from duco_server.infra.repos.blocks import (
    BlockExportRow,
    BlocksRepository,
    ChainState,
)
from duco_server.infra.repos.miner_sessions import MinerSessionRepository, MinerSnapshot
from duco_server.infra.repos.pools import PoolExportRow, PoolsRepository
from duco_server.infra.repos.prices import PriceRepository
from duco_server.infra.repos.transactions import (
    TransactionExportRow,
    TransactionRepository,
)
from duco_server.infra.repos.users import (
    BalanceExportRow,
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


@contextmanager
def _write_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        path,
        timeout=SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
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
                    row.sharetime,
                    row.accepted,
                    row.rejected,
                    row.diff,
                    row.software,
                    row.identifier,
                    row.algorithm,
                    row.pool,
                    row.walletid,
                    row.threads,
                    row.kolkaid,
                    row.ping,
                    row.iot,
                    row.sharerate,
                )
                for row in rows
            ],
        )
    return len(rows)


def write_transactions_db(path: Path, rows: Sequence[TransactionExportRow]) -> int:
    """Atomically replace the legacy `Transactions` table."""
    with _write_transaction(path) as connection:
        connection.execute("DROP TABLE IF EXISTS Transactions")
        connection.execute(
            "CREATE TABLE Transactions ("
            "id INTEGER PRIMARY KEY, timestamp INTEGER, username TEXT, "
            "recipient TEXT, amount REAL, hash TEXT, memo TEXT, ip_addr TEXT)"
        )
        connection.executemany(
            "INSERT INTO Transactions "
            "(id, timestamp, username, recipient, amount, hash, memo, ip_addr) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row.id,
                    row.timestamp,
                    row.username,
                    row.recipient,
                    row.amount,
                    row.tx_hash,
                    row.memo,
                    row.ip_addr,
                )
                for row in rows
            ],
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
    total_hashrate = 0.0
    ducos1_hashrate = 0.0
    xxhash_hashrate = 0.0
    net_wattage = 0.0
    active_miners = 0
    for miner in miners:
        if miner.username in banned_set or miner.hashrate > 10_000_000:
            continue
        active_miners += 1
        total_hashrate += miner.hashrate
        if (miner.algorithm or "").upper() == "DUCO-S1":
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
        "Pool hashrate": _scientific_prefix("H/s", total_hashrate, 2),
        "DUCO-S1 hashrate": _scientific_prefix(
            "H/s",
            ducos1_hashrate,
            1,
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
            0.0,
            1,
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


def _atomic_write_text(path: Path, text: str) -> None:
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
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def write_json_atomic(path: Path, payload: object) -> None:
    """Write a JSON feed through a temporary file and atomic replace."""
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))


def write_banned_txt(path: Path, usernames: Sequence[str]) -> None:
    """Write the legacy newline-separated `banned.txt` moderation list."""
    _atomic_write_text(path, "".join(f"{username}\n" for username in usernames))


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
        _atomic_write_text(target_dir / source.name, text)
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
    output_dir: Path = Path("config")
    public_dir: Path = Path(".")
    jailed_file: Path = Path("config/jailed.txt")
    notices_source_dir: Path | None = None
    pool_rewards_file: Path | None = Path("config/poolrewards.json")
    server_version: str = "2.0.0"
    interval_seconds: float = DEFAULT_EXPORT_INTERVAL_SECONDS
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0:
            raise ValueError("exporter interval must be positive")

    async def run_once(self) -> ExportResult | None:
        """Write all read-model snapshots and public feeds, returning None on failure."""
        try:
            now = self.clock()
            miner_rows = await self.miners.list_active(now=now)
            transaction_rows = await self.transactions.list_for_export()
            pool_rows = await self.pools.list_for_export()
            block_rows = await self.blocks.list_for_export()
            balance_rows = await self.users.list_balances_for_export()
            banned_rows = await self.users.list_banned_usernames()
            user_stats = await self.users.get_api_stats()
            chain_state = await self.blocks.get_chain_state()
            price_rows = await self.prices.latest_prices()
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
                directory / TRANSACTIONS_FILENAME,
                transaction_rows,
            )
            await asyncio.to_thread(
                write_pools_db,
                directory / POOLS_FILENAME,
                pool_rows,
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / FOUND_BLOCKS_FILENAME,
                build_found_blocks_json(block_rows),
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / BALANCES_FILENAME,
                build_balances_json(balance_rows),
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / TRANSACTIONS_JSON_FILENAME,
                build_transactions_json(transaction_rows),
            )
            await asyncio.to_thread(
                write_banned_txt,
                public / BANNED_FILENAME,
                banned_rows,
            )
            await asyncio.to_thread(
                write_json_atomic,
                public / JAILED_FILENAME,
                list(jailed_rows),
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
            output_dir=args.output_dir,
            public_dir=args.public_dir,
            jailed_file=args.jailed_file,
            notices_source_dir=args.notices_dir,
            pool_rewards_file=args.pool_rewards_file,
            server_version=settings.server_ver,
            interval_seconds=args.interval,
        )
        if args.once:
            return 0 if await worker.run_once() is not None else 1
        await worker.run_forever()
        return 0
    finally:
        await database.close()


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
