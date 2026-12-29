"""Tests for the REST API read-model exporter."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from duco_server.infra.repos.miner_sessions import MinerSnapshot
from duco_server.infra.repos.pools import PoolExportRow
from duco_server.infra.repos.transactions import TransactionExportRow
from duco_server.workers.exporter import (
    DEFAULT_EXPORT_INTERVAL_SECONDS,
    MINERAPI_FILENAME,
    POOLS_FILENAME,
    TRANSACTIONS_FILENAME,
    ExporterWorker,
    build_parser,
    write_minerapi_db,
    write_pools_db,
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
        "SELECT id, timestamp, username, recipient, amount, hash, memo, ip_addr FROM Transactions",
    ) == [
        (
            10,
            int(NOW.timestamp()),
            "alice",
            "bob",
            12.5,
            "abc123",
            "rent",
            "127.0.0.1",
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


def _worker(
    output_dir: Path,
    *,
    miners: FakeMiners | None = None,
    transactions: FakeTransactions | None = None,
    pools: FakePools | None = None,
    interval_seconds: float = DEFAULT_EXPORT_INTERVAL_SECONDS,
) -> ExporterWorker:
    return ExporterWorker(
        miners=miners or FakeMiners(rows=(MINER,)),  # type: ignore[arg-type]
        transactions=transactions or FakeTransactions(rows=(TRANSACTION,)),  # type: ignore[arg-type]
        pools=pools or FakePools(rows=(POOL,)),  # type: ignore[arg-type]
        output_dir=output_dir,
        interval_seconds=interval_seconds,
        clock=lambda: NOW,
    )


async def test_exporter_run_once_writes_all_read_models(tmp_path: Path) -> None:
    miners = FakeMiners(rows=(MINER,))
    worker = _worker(
        tmp_path / "config",
        miners=miners,
        transactions=FakeTransactions(rows=(TRANSACTION,)),
        pools=FakePools(rows=(POOL,)),
    )

    result = await worker.run_once()

    assert result is not None
    assert (result.miners, result.transactions, result.pools) == (1, 1, 1)
    assert miners.active_calls == [NOW]
    config_dir = tmp_path / "config"
    assert _rows(config_dir / MINERAPI_FILENAME, "SELECT COUNT(*) FROM Miners") == [(1,)]
    assert _rows(
        config_dir / TRANSACTIONS_FILENAME,
        "SELECT COUNT(*) FROM Transactions",
    ) == [(1,)]
    assert _rows(config_dir / POOLS_FILENAME, "SELECT COUNT(*) FROM PoolList") == [(1,)]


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


def test_exporter_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.once is False
    assert args.interval == DEFAULT_EXPORT_INTERVAL_SECONDS
    assert args.output_dir == Path("config")
