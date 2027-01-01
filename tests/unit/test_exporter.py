"""Tests for the REST API read-model exporter."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from duco_server.infra.repos.alts import LegacyAltAccountRow
from duco_server.infra.repos.blocks import BlockExportRow, ChainState
from duco_server.infra.repos.legacy_read_models import (
    GiftCardRow,
    LimitRow,
    NetworkStatRow,
)
from duco_server.infra.repos.miner_sessions import MinerSnapshot
from duco_server.infra.repos.pools import PoolExportRow
from duco_server.infra.repos.prices import PriceHistoryRow
from duco_server.infra.repos.transactions import TransactionExportRow
from duco_server.infra.repos.users import (
    BalanceExportRow,
    LegacyUserRow,
    UserApiStats,
)
from duco_server.workers.exporter import (
    API_JSON_FILENAME,
    BALANCES_FILENAME,
    BANNED_FILENAME,
    DEFAULT_EXPORT_INTERVAL_SECONDS,
    FOUND_BLOCKS_FILENAME,
    JAILED_FILENAME,
    MINERAPI_FILENAME,
    POOLS_FILENAME,
    PRICES_JSON_FILENAME,
    TRANSACTIONS_FILENAME,
    TRANSACTIONS_JSON_FILENAME,
    ExporterWorker,
    build_api_json,
    build_parser,
    build_prices_json,
    read_jailed_usernames,
    read_pool_rewards_difficulty,
    read_system_stats,
    sync_notices,
    write_active_users_db,
    write_alt_accounts_db,
    write_banned_txt,
    write_gift_cards_db,
    write_json_atomic,
    write_legacy_users_db,
    write_limits_db,
    write_minerapi_db,
    write_pools_db,
    write_prices_db,
    write_transactions_db,
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

MINER = MinerSnapshot(
    threadid="thread-1",
    username="alice",
    hashrate=42.5,
    sharetime=0.25,
    accepted=3,
    rejected=1,
    diff=32,
    software="duco-miner",
    identifier="rig-1",
    algorithm="duco-s1",
    pool="pool-1",
    walletid="wallet-1",
    threads=2,
    kolkaid=7,
    ping=15,
    iot="none",
    sharerate=8,
)
TRANSACTION = TransactionExportRow(
    id=10,
    timestamp=int(NOW.timestamp()),
    username="alice",
    recipient="bob",
    amount=12.5,
    tx_hash="abc123",
    memo="rent",
    ip_addr="127.0.0.1",
)
POOL = PoolExportRow(
    identifier="pool-1",
    name="Pool One",
    ip="pool.example",
    port=2811,
    status="True",
    hidden=False,
    cpu=1.5,
    ram=2.5,
    connections=4,
    icon="fa-server",
    lastsync=int(NOW.timestamp()),
    region="EU",
    pool_type="Official",
    disabled=False,
    url="https://pool.example",
)
BLOCK = BlockExportRow(
    hash="block-hash",
    ts=NOW,
    finder="alice",
    amount=Decimal("10.5"),
)
BALANCE = BalanceExportRow(username="alice", balance=Decimal("12.5000000000"))


def _rows(path: Path, query: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.close()


def test_sqlite_writers_create_wal_snapshots_with_legacy_columns(tmp_path: Path) -> None:
    minerapi = tmp_path / "config" / MINERAPI_FILENAME
    transactions = tmp_path / "config" / TRANSACTIONS_FILENAME
    pools = tmp_path / "config" / POOLS_FILENAME

    assert write_minerapi_db(minerapi, [MINER]) == 1
    assert write_transactions_db(transactions, [TRANSACTION]) == 1
    assert write_pools_db(pools, [POOL]) == 1

    assert _rows(minerapi, "PRAGMA journal_mode") == [("wal",)]
    assert _rows(
        minerapi,
        "SELECT threadid, username, hashrate, sharetime, accepted, rejected, "
        "diff, software, identifier, algorithm, pool, walletid, threads, "
        "kolkaid, ping, iot, sharerate FROM Miners",
    ) == [
        (
            "thread-1",
            "alice",
            42.5,
            0.25,
            3,
            1,
            32,
            "duco-miner",
            "rig-1",
            "duco-s1",
            "pool-1",
            "wallet-1",
            2,
            7,
            15,
            "none",
            8,
        )
    ]
    assert _rows(
        transactions,
        "SELECT timestamp, username, recipient, amount, hash, memo, id, ip_addr FROM Transactions",
    ) == [
        (
            "29/12/2026 12:00:00",
            "alice",
            "bob",
            12.5,
            "abc123",
            "rent",
            10,
            None,
        )
    ]
    assert [column[1] for column in _rows(transactions, "PRAGMA table_info(Transactions)")] == [
        "timestamp",
        "username",
        "recipient",
        "amount",
        "hash",
        "memo",
        "id",
        "ip_addr",
    ]
    assert _rows(
        transactions,
        "SELECT id, timestamp, username, recipient, amount, hash, memo, ip_addr FROM Transactions",
    ) == [
        (
            10,
            "29/12/2026 12:00:00",
            "alice",
            "bob",
            12.5,
            "abc123",
            "rent",
            None,
        )
    ]
    assert _rows(
        pools,
        "SELECT identifier, name, ip, port, Status, hidden, cpu, ram, connections, "
        "icon, lastsync, region, type, disabled, url FROM PoolList",
    ) == [
        (
            "pool-1",
            "Pool One",
            "pool.example",
            2811,
            "True",
            0,
            1.5,
            2.5,
            4,
            "fa-server",
            int(NOW.timestamp()),
            "EU",
            "Official",
            0,
            "https://pool.example",
        )
    ]


def test_sqlite_writers_replace_previous_snapshot(tmp_path: Path) -> None:
    minerapi = tmp_path / MINERAPI_FILENAME
    write_minerapi_db(
        minerapi,
        [
            MINER,
            MinerSnapshot(
                threadid="thread-2",
                username="bob",
                hashrate=1.0,
                sharetime=None,
                accepted=0,
                rejected=0,
                diff=None,
                software=None,
                identifier=None,
                algorithm=None,
                pool=None,
                walletid=None,
                threads=None,
                kolkaid=None,
                ping=0,
                iot=None,
                sharerate=None,
            ),
        ],
    )

    write_minerapi_db(minerapi, [])

    assert _rows(minerapi, "SELECT COUNT(*) FROM Miners") == [(0,)]


@dataclass
class FakeMiners:
    rows: tuple[MinerSnapshot, ...] = ()
    active_calls: list[datetime] = field(default_factory=list)
    error: Exception | None = None

    async def list_active(self, *, now: datetime) -> tuple[MinerSnapshot, ...]:
        self.active_calls.append(now)
        if self.error is not None:
            raise self.error
        return self.rows


@dataclass
class FakeTransactions:
    rows: tuple[TransactionExportRow, ...] = ()
    calls: int = 0

    async def list_for_export(self) -> tuple[TransactionExportRow, ...]:
        self.calls += 1
        return self.rows


@dataclass
class FakePools:
    rows: tuple[PoolExportRow, ...] = ()
    calls: int = 0

    async def list_for_export(self) -> tuple[PoolExportRow, ...]:
        self.calls += 1
        return self.rows


@dataclass
class FakeBlocks:
    rows: tuple[BlockExportRow, ...] = ()
    chain_state: ChainState = field(
        default_factory=lambda: ChainState(blocks=5, last_block_hash="latest-hash")
    )
    calls: int = 0

    async def list_for_export(self) -> tuple[BlockExportRow, ...]:
        self.calls += 1
        return self.rows

    async def get_chain_state(self) -> ChainState:
        return self.chain_state


@dataclass
class FakeUsers:
    balance_rows: tuple[BalanceExportRow, ...] = ()
    banned: tuple[str, ...] = ()
    balance_calls: int = 0
    banned_calls: int = 0

    async def list_balances_for_export(self) -> tuple[BalanceExportRow, ...]:
        self.balance_calls += 1
        return self.balance_rows

    async def list_banned_usernames(self) -> tuple[str, ...]:
        self.banned_calls += 1
        return self.banned

    async def get_api_stats(self) -> UserApiStats:
        return UserApiStats(
            registered_users=2,
            total_balance=Decimal("13.5"),
            richest=self.balance_rows[:10],
        )

    async def list_for_legacy_read_model(self) -> tuple[LegacyUserRow, ...]:
        return ()


@dataclass
class FakePrices:
    rows: dict[str, Decimal] = field(
        default_factory=lambda: {
            "xmg": Decimal("0.00025"),
            "bch": Decimal("0.00003"),
            "trx": Decimal("0.00008"),
            "nano": Decimal("0.00001"),
            "sunswap": Decimal("0.00001"),
            "max": Decimal("0.00025"),
        }
    )
    calls: int = 0

    async def latest_prices(self) -> dict[str, Decimal]:
        self.calls += 1
        return self.rows

    async def list_history(self) -> tuple[PriceHistoryRow, ...]:
        return ()


@dataclass
class FakeAlts:
    alt_rows: tuple[LegacyAltAccountRow, ...] = ()
    chain_rows: tuple[tuple[str, str], ...] = ()

    async def list_legacy_alt_accounts(self) -> tuple[LegacyAltAccountRow, ...]:
        return self.alt_rows

    async def list_chain_accounts(self) -> tuple[tuple[str, str], ...]:
        return self.chain_rows


@dataclass
class FakeLegacy:
    gift_rows: tuple[GiftCardRow, ...] = ()
    limit_rows: tuple[LimitRow, ...] = ()
    network_rows: tuple[NetworkStatRow, ...] = ()

    async def list_gift_cards(self) -> tuple[GiftCardRow, ...]:
        return self.gift_rows

    async def list_limits(self) -> tuple[LimitRow, ...]:
        return self.limit_rows

    async def list_network_stats(self) -> tuple[NetworkStatRow, ...]:
        return self.network_rows


def _worker(
    output_dir: Path,
    *,
    miners: FakeMiners | None = None,
    transactions: FakeTransactions | None = None,
    pools: FakePools | None = None,
    blocks: FakeBlocks | None = None,
    users: FakeUsers | None = None,
    prices: FakePrices | None = None,
    alts: FakeAlts | None = None,
    legacy: FakeLegacy | None = None,
    jailed_file: Path | None = None,
    notices_source_dir: Path | None = None,
    interval_seconds: float = DEFAULT_EXPORT_INTERVAL_SECONDS,
) -> ExporterWorker:
    return ExporterWorker(
        miners=miners or FakeMiners(rows=(MINER,)),  # type: ignore[arg-type]
        transactions=transactions or FakeTransactions(rows=(TRANSACTION,)),  # type: ignore[arg-type]
        pools=pools or FakePools(rows=(POOL,)),  # type: ignore[arg-type]
        blocks=blocks or FakeBlocks(rows=(BLOCK,)),  # type: ignore[arg-type]
        users=users or FakeUsers(balance_rows=(BALANCE,), banned=("mallory",)),  # type: ignore[arg-type]
        prices=prices or FakePrices(),  # type: ignore[arg-type]
        alts=alts or FakeAlts(),  # type: ignore[arg-type]
        legacy=legacy or FakeLegacy(),  # type: ignore[arg-type]
        output_dir=output_dir,
        public_dir=output_dir.parent,
        jailed_file=jailed_file or output_dir.parent / "missing-jailed.txt",
        notices_source_dir=notices_source_dir,
        interval_seconds=interval_seconds,
        clock=lambda: NOW,
    )


async def test_exporter_run_once_writes_all_read_models(tmp_path: Path) -> None:
    miners = FakeMiners(rows=(MINER,))
    blocks = FakeBlocks(rows=(BLOCK,))
    users = FakeUsers(balance_rows=(BALANCE,), banned=("mallory",))
    jailed_file = tmp_path / "jailed.txt"
    jailed_file.write_text("# comment\nchair\n\nchair\nbob\n", encoding="utf-8")
    notices_source = tmp_path / "notices-src"
    notices_source.mkdir()
    (notices_source / "one.json").write_text('{"message": "hi"}', encoding="utf-8")
    (notices_source / "bad.json").write_text("{not-json", encoding="utf-8")
    worker = _worker(
        tmp_path / "config",
        miners=miners,
        transactions=FakeTransactions(rows=(TRANSACTION,)),
        pools=FakePools(rows=(POOL,)),
        blocks=blocks,
        users=users,
        jailed_file=jailed_file,
        notices_source_dir=notices_source,
    )

    result = await worker.run_once()

    assert result is not None
    assert (
        result.miners,
        result.transactions,
        result.pools,
        result.blocks,
        result.balances,
        result.banned,
        result.jailed,
        result.notices,
    ) == (1, 1, 1, 1, 1, 1, 2, 1)
    assert miners.active_calls == [NOW]
    config_dir = tmp_path / "config"
    assert _rows(config_dir / MINERAPI_FILENAME, "SELECT COUNT(*) FROM Miners") == [(1,)]
    assert _rows(
        config_dir / TRANSACTIONS_FILENAME,
        "SELECT COUNT(*) FROM Transactions",
    ) == [(1,)]
    assert _rows(config_dir / POOLS_FILENAME, "SELECT COUNT(*) FROM PoolList") == [(1,)]
    found_blocks = json.loads((tmp_path / FOUND_BLOCKS_FILENAME).read_text(encoding="utf-8"))
    assert found_blocks == {
        "block-hash": {
            "Date": "29/12/2026",
            "Time": "12:00:00",
            "Finder": "alice",
            "Amount generated": 10.5,
        }
    }
    balances = json.loads((tmp_path / BALANCES_FILENAME).read_text(encoding="utf-8"))
    assert balances == {"alice": "12.5 DUCO"}
    transactions = json.loads((tmp_path / TRANSACTIONS_JSON_FILENAME).read_text(encoding="utf-8"))
    assert transactions == {
        "abc123": {
            "Date": "29/12/2026",
            "Time": "12:00:00",
            "Sender": "alice",
            "Recipient": "bob",
            "Amount": 12.5,
        }
    }
    assert (tmp_path / BANNED_FILENAME).read_text(encoding="utf-8") == "mallory\n"
    assert json.loads((tmp_path / JAILED_FILENAME).read_text(encoding="utf-8")) == [
        "chair",
        "bob",
    ]
    assert json.loads((config_dir / "notices" / "one.json").read_text(encoding="utf-8")) == {
        "message": "hi"
    }
    assert not (config_dir / "notices" / "bad.json").exists()
    prices = json.loads((config_dir / PRICES_JSON_FILENAME).read_text(encoding="utf-8"))
    assert prices["xmg"] == 0.00025
    assert prices["nodes"] == 0.0
    assert prices["max"] == 0.00025
    api = json.loads((tmp_path / API_JSON_FILENAME).read_text(encoding="utf-8"))
    assert api["Server version"] == "2.0.0"
    assert api["Active connections"] == 1
    assert api["Mined blocks"] == 5
    assert api["Last block hash"] == "latest-hash"
    assert api["Registered users"] == 2
    assert api["Kolka"] == {"Jailed": 2, "Banned": 1}
    assert api["Miner distribution"]["Other"] == 1
    assert api["Miner distribution"]["All"] == 1
    assert api["Top 10 richest miners"] == ["12.5 DUCO - alice"]


def test_api_and_prices_builders_cover_legacy_fields() -> None:
    prices = build_prices_json({"xmg": Decimal("0.123456789")})
    assert prices["xmg"] == 0.123457
    assert prices["max"] == 0.123457
    assert prices["bch"] == 0.0

    miner = MINER
    payload = build_api_json(
        server_version="3.0",
        now=NOW,
        miners=(miner,),
        prices={"xmg": Decimal("0.00025"), "max": Decimal("0.00025")},
        stats=UserApiStats(
            registered_users=3,
            total_balance=Decimal("15.5"),
            richest=(BALANCE,),
        ),
        chain_state=ChainState(blocks=7, last_block_hash="hash-7"),
        banned=("eve",),
    )
    assert payload["Server version"] == 3.0
    assert payload["Last update"] == "29/12/2026 12:00:00 (UTC)"
    assert payload["Last sync"] == int(NOW.timestamp())
    assert payload["All-time mined DUCO"] == 15.5
    assert payload["Mined blocks"] == 7
    assert payload["Duco price"] == 0.00025
    assert payload["Kolka"] == {"Jailed": 0, "Banned": 1}


def test_json_and_text_writers_replace_atomically_without_temp_leftovers(
    tmp_path: Path,
) -> None:
    json_path = tmp_path / "feed.json"
    write_json_atomic(json_path, {"ok": True})
    write_json_atomic(json_path, {"ok": False})

    assert json.loads(json_path.read_text(encoding="utf-8")) == {"ok": False}
    assert [path.name for path in tmp_path.iterdir()] == ["feed.json"]

    banned_path = tmp_path / "banned.txt"
    write_banned_txt(banned_path, ["alice", "bob"])
    assert banned_path.read_text(encoding="utf-8") == "alice\nbob\n"


async def test_exporter_run_once_returns_none_on_failure(tmp_path: Path) -> None:
    worker = _worker(
        tmp_path,
        miners=FakeMiners(error=RuntimeError("database down")),
    )

    assert await worker.run_once() is None


async def test_exporter_validates_interval_and_stops_immediately(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="interval"):
        _worker(tmp_path, interval_seconds=0)

    miners = FakeMiners()
    worker = _worker(tmp_path, miners=miners, interval_seconds=0.01)
    stop = asyncio.Event()
    stop.set()

    await worker.run_forever(stop)
    assert miners.active_calls == []


def test_transactions_export_schema_marker_and_watermark(tmp_path: Path) -> None:
    from duco_server.workers.exporter import (
        _read_watermark,
        _transactions_schema_current,
        _write_watermark,
    )

    path = tmp_path / "transactions.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE Transactions (timestamp TEXT, username TEXT, recipient TEXT, "
        "amount REAL, hash TEXT, memo TEXT, id INTEGER PRIMARY KEY, ip_addr TEXT)"
    )
    old.commit()
    old.close()
    assert _transactions_schema_current(path) is False

    assert write_transactions_db(path, [TRANSACTION]) == 1
    assert _transactions_schema_current(path) is True

    watermark = tmp_path / "transactions.watermark"
    assert _read_watermark(watermark) is None
    _write_watermark(watermark, 42)
    assert _read_watermark(watermark) == 42


def test_exporter_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.once is False
    assert args.interval == DEFAULT_EXPORT_INTERVAL_SECONDS
    assert args.output_dir == Path("config")
    assert args.public_dir == Path(".")
    assert args.jailed_file == Path("config/jailed.txt")
    assert args.notices_dir is None


def test_legacy_read_model_writers_create_app_sqlite_files(tmp_path: Path) -> None:
    user = LegacyUserRow(
        username="alice",
        password="$2b$hash",
        email="alice@example.com",
        balance=Decimal("12.5"),
        created_at=NOW,
        rig_verified=True,
        rig_verified_at=NOW,
        rig_verified_by="admin",
        miner_password=1234,
        stake=1,
        warnings=0,
        trustscore=6,
        reg_country="EU",
        ban_reason="None",
        ban=0,
        max_miners=2,
    )
    users_db = tmp_path / "crypto_database.db"
    cards_db = tmp_path / "gift_cards.db"
    limits_db = tmp_path / "limits.db"
    alts_db = tmp_path / "alt_accounts.db"
    prices_db = tmp_path / "charts" / "prices.db"
    active_db = tmp_path / "charts" / "active_users.db"

    assert write_legacy_users_db(users_db, [user]) == 1
    assert (
        write_gift_cards_db(
            cards_db,
            [GiftCardRow("KEY1", NOW, "alice", Decimal("5"))],
        )
        == 1
    )
    assert (
        write_limits_db(
            limits_db,
            [LimitRow("alice", 500.0, NOW)],
        )
        == 1
    )
    assert (
        write_alt_accounts_db(
            alts_db,
            [LegacyAltAccountRow("127.0.0.1", "alice,bob", NOW)],
            [("addr-1", "alice")],
        )
        == 2
    )
    assert (
        write_prices_db(
            prices_db,
            [PriceHistoryRow("xmg", int(NOW.timestamp()), NOW.date(), Decimal("0.00025"))],
        )
        == 1
    )
    assert (
        write_active_users_db(
            active_db,
            [NetworkStatRow(NOW.date(), int(NOW.timestamp()), 10, 5, "1 GH/s")],
        )
        == 1
    )

    assert _rows(
        users_db,
        "SELECT username, password, miner_password, balance, created, rig_verified FROM Users",
    ) == [("alice", "!locked!", None, 12.5, "29/12/2026 12:00:00", "yes@1798545600.0@admin")]
    card_rows = _rows(cards_db, "SELECT key, username, value FROM Cards")
    assert len(card_rows) == 1
    assert card_rows[0][0] != "KEY1"
    assert len(card_rows[0][0]) == 64
    assert card_rows[0][1:] == ("alice", 5.0)
    assert _rows(limits_db, "SELECT username, exlimit FROM Limits") == [("alice", 500.0)]
    alt_rows = _rows(alts_db, "SELECT ip_addr, usernames, change FROM alt_accounts")
    assert len(alt_rows) == 1
    assert alt_rows[0][0] != "127.0.0.1"
    assert len(alt_rows[0][0]) == 32
    assert alt_rows[0][1:] == ("alice,bob", int(NOW.timestamp()))
    assert _rows(alts_db, "SELECT address, username FROM chain_accounts") == [("addr-1", "alice")]
    assert _rows(prices_db, "SELECT day_unix, day, price FROM prices_xmg") == [
        (int(NOW.timestamp()), "2026-12-29", 0.00025)
    ]
    assert _rows(
        active_db,
        "SELECT day_unix, day, registeredusers, activeminers, hashrate FROM data",
    ) == [(int(NOW.timestamp()), "2026-12-29", 10, 5, "1 GH/s")]


def test_read_pool_rewards_difficulty_reads_net_difficulty(tmp_path: Path) -> None:
    rewards_file = tmp_path / "poolrewards.json"
    rewards_file.write_text(
        json.dumps({"NET": {"difficulty": 200000}}),
        encoding="utf-8",
    )
    assert read_pool_rewards_difficulty(rewards_file) == 200000
    assert read_pool_rewards_difficulty(None) == 0
    assert read_pool_rewards_difficulty(tmp_path / "missing.json") == 0

    rewards_file.write_text(json.dumps({"NET": {"difficulty": -5}}), encoding="utf-8")
    assert read_pool_rewards_difficulty(rewards_file) == 0
    rewards_file.write_text("{bad", encoding="utf-8")
    assert read_pool_rewards_difficulty(rewards_file) == 0
    rewards_file.write_text(json.dumps({"NET": {"difficulty": True}}), encoding="utf-8")
    assert read_pool_rewards_difficulty(rewards_file) == 0


def test_read_system_stats_rounds_cpu_and_ram(monkeypatch: Any) -> None:
    from duco_server.workers import exporter as exporter_module

    class FakeMemory:
        percent = 37.25

    monkeypatch.setattr(exporter_module.psutil, "cpu_percent", lambda interval: 12.345)
    monkeypatch.setattr(exporter_module.psutil, "virtual_memory", lambda: FakeMemory())
    stats = read_system_stats()
    assert stats.cpu_percent == 12.3
    assert stats.ram_percent == 37.2


def test_jailed_reader_and_notice_sync_helpers(tmp_path: Path) -> None:
    assert read_jailed_usernames(tmp_path / "missing.txt") == ()

    jail_file = tmp_path / "jailed.txt"
    jail_file.write_text("alice\n# ignored\n\nbob\nalice\n", encoding="utf-8")
    assert read_jailed_usernames(jail_file) == ("alice", "bob")

    source = tmp_path / "notices-src"
    target = tmp_path / "notices-out"
    assert sync_notices(source, target) == 0
    source.mkdir()
    (source / "ok.json").write_text('{"ok": true}', encoding="utf-8")
    (source / "bad.json").write_text("not json", encoding="utf-8")
    (source / "ignore.txt").write_text("{}", encoding="utf-8")
    assert sync_notices(source, target) == 1
    assert (target / "ok.json").read_text(encoding="utf-8") == '{"ok": true}'
