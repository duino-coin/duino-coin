"""Tests for legacy SQLite to PostgreSQL ETL."""

from __future__ import annotations

import base64
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from duco_server.workers.etl import (
    LegacyEtl,
    _parse_ip,
    _parse_miner_password,
    parse_rig_verified,
    sync_legacy_files,
)


class FakeConnection:
    def __init__(self) -> None:
        self.executemany_calls: list[tuple[str, list[tuple[Any, ...]]]] = []
        self.existing_users = 0

    async def fetchval(self, query: str, *args: Any) -> Any:
        del args
        if "COUNT" in query:
            return self.existing_users
        return None

    async def executemany(self, query: str, payload: list[tuple[Any, ...]]) -> None:
        self.executemany_calls.append((query, payload))


class FakeDatabase:
    def __init__(self) -> None:
        self.connection = FakeConnection()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[FakeConnection]:
        yield self.connection


def _create_sqlite(path: Path, statements: list[str]) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    return connection


def _build_legacy_dir(tmp_path: Path) -> Path:
    root = tmp_path / "legacy"
    config = root / "config"
    charts = root / "charts"
    users = _create_sqlite(
        config / "crypto_database.db",
        [
            "CREATE TABLE Users (username TEXT, password BLOB, email TEXT, "
            "balance REAL, created TEXT, rig_verified TEXT, miner_password, "
            "stake INT, warnings INT, trustscore INT, reg_country TEXT, "
            "ban_reason TEXT, ban INT, max_miners INT)",
        ],
    )
    alice_miner_password = base64.b64encode(b"1234")
    bob_miner_password = base64.b64encode(b"password")
    user_rows = [
        (
            "alice",
            b"$2b$alice",
            "ALICE@Example.com",
            10.5,
            "20/06/2022 19:26:22",
            "yes@1700000000@admin",
            alice_miner_password,
            1,
            0,
            6,
            "EU",
            "None",
            0,
            2,
        ),
        (
            "bob",
            b"$2b$bob",
            "alice@example.com",
            5.0,
            "before 23.08.2021",
            "no,1700000000,mod",
            bob_miner_password,
            0,
            0,
            5,
            "Not saved",
            "Unknown",
            0,
            0,
        ),
        (
            "carol",
            b"$2b$carol",
            None,
            -3.0,
            "bad-date",
            "No",
            0,
            0,
            0,
            5,
            "Not saved",
            "Unknown",
            0,
            0,
        ),
        (
            "bad name",
            b"$2b$bad",
            "bad@example.com",
            1.0,
            "20/06/2022 19:26:22",
            "No",
            0,
            0,
            0,
            5,
            "Not saved",
            "Unknown",
            0,
            0,
        ),
    ]
    users.executemany(
        "INSERT INTO Users VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        user_rows,
    )
    users.commit()
    users.close()

    blocks = _create_sqlite(
        config / "foundBlocks.db",
        [
            "CREATE TABLE Blocks (timestamp TEXT, finder TEXT, amount REAL, hash TEXT)",
            "INSERT INTO Blocks VALUES "
            "('18/04/2021 09:36:55', 'Timelancer (DUCO-S1)', 0.7, 'hash-1')",
        ],
    )
    blocks.close()

    chain = _create_sqlite(
        config / "duino_blockchain.db",
        [
            "CREATE TABLE Server (blocks REAL, lastBlockHash TEXT)",
            "INSERT INTO Server VALUES (123.0, 'last-hash')",
        ],
    )
    chain.close()

    pools = _create_sqlite(
        config / "pools_database.db",
        [
            "CREATE TABLE PoolList (identifier TEXT UNIQUE, name TEXT UNIQUE, "
            "ip TEXT, port TEXT, Status TEXT, hidden TEXT, cpu REAL, ram REAL, "
            "connections INT, icon TEXT, lastsync INTEGER, region TEXT, type TEXT, "
            "disabled TEXT)",
            "INSERT INTO PoolList VALUES "
            "('pool-1', 'Pool One', 'pool.example', '2811', 'True', 'False', "
            "12.5, 40.0, 7, 'fa-server', 1700000000, 'EU', 'Official', 'False')",
        ],
    )
    pools.close()

    transactions = _create_sqlite(
        config / "transactions.db",
        [
            "CREATE TABLE Transactions (timestamp TEXT, username TEXT, "
            "recipient TEXT, amount REAL, hash TEXT, memo TEXT, id INTEGER, ip_addr TEXT)",
            "INSERT INTO Transactions VALUES "
            "('20/06/2021 13:07:58', 'alice', 'bob', 2.5, 'tx-1', 'None', 1, '127.0.0.1')",
            "INSERT INTO Transactions VALUES "
            "('20/06/2021 13:08:54', 'alice', '', 1.0, 'tx-2', 'Reward', 2, 'None')",
            "INSERT INTO Transactions VALUES "
            "('20/06/2021 13:09:47', 'ghost', 'bob', 1.0, 'tx-3', 'None', 3, 'None')",
            "INSERT INTO Transactions VALUES "
            "('bad-ts', 'alice', 'bob', 1.0, 'tx-4', 'None', 4, 'None')",
        ],
    )
    transactions.close()

    alts = _create_sqlite(
        config / "alt_accounts.db",
        [
            "CREATE TABLE alt_accounts (ip_addr TEXT UNIQUE, usernames TEXT, change INTEGER)",
            "INSERT INTO alt_accounts VALUES ('127.0.0.1', 'alice, bob', 1700000000)",
            "INSERT INTO alt_accounts VALUES ('not-ip', 'alice', 1700000000)",
            "CREATE TABLE chain_accounts (address TEXT, username TEXT)",
            "INSERT INTO chain_accounts VALUES ('addr-1', 'alice')",
        ],
    )
    alts.close()

    cards = _create_sqlite(
        config / "gift_cards.db",
        [
            "CREATE TABLE Cards (timestamp REAL, username TEXT, value REAL, key TEXT UNIQUE)",
            "INSERT INTO Cards VALUES (1700000000.5, 'alice', 5.0, 'CARD1')",
        ],
    )
    cards.close()

    limits = _create_sqlite(
        config / "limits.db",
        [
            "CREATE TABLE Limits (username TEXT, exlimit REAL, last REAL)",
            "INSERT INTO Limits VALUES ('alice', 500.0, 1700000000)",
        ],
    )
    limits.close()

    prices = _create_sqlite(
        charts / "prices.db",
        [
            "CREATE TABLE prices_xmg (day_unix INT UNIQUE, day TEXT UNIQUE, price REAL)",
            "INSERT INTO prices_xmg VALUES (1798070400, '2026-12-24', 0.00025)",
        ],
    )
    prices.close()

    active = _create_sqlite(
        charts / "active_users.db",
        [
            "CREATE TABLE data (day_unix INTEGER UNIQUE, day TEXT UNIQUE, "
            "registeredusers INTEGER, activeminers INTEGER, hashrate TEXT)",
            "INSERT INTO data VALUES (1790380800, '2026-09-26', 125430, 10006, '1.9 GH/s')",
        ],
    )
    active.close()

    historic = _create_sqlite(
        config / "historic_data.db",
        [
            "CREATE TABLE balance_data (id INTEGER PRIMARY KEY, username TEXT, "
            "timestamp INTEGER, balance REAL)",
            "INSERT INTO balance_data VALUES (49052, 'alice', 1717363471, 0.007)",
        ],
    )
    historic.close()

    iot = _create_sqlite(
        config / "iot_data.db",
        [
            "CREATE TABLE iot_data (id INTEGER PRIMARY KEY, username TEXT, "
            "timestamp INTEGER, threadid TEXT, name TEXT, value TEXT)",
            "INSERT INTO iot_data VALUES (1379, 'alice', 1716647045, 'thread-1', "
            "'CPU temperature', '51.12*C')",
        ],
    )
    iot.close()

    cube = _create_sqlite(
        config / "ducocube_earnings.db",
        [
            "CREATE TABLE dailyprofits (username TEXT PRIMARY KEY, balance REAL, "
            "last_update INTEGER)",
            "INSERT INTO dailyprofits VALUES ('alice', 10.5, 1700000000.5)",
            "CREATE TABLE users (username TEXT PRIMARY KEY, balance REAL, last_update INTEGER)",
            "INSERT INTO users VALUES ('alice', 20.5, 1700000000)",
        ],
    )
    cube.close()

    tokens = _create_sqlite(
        config / "tempTokens.db",
        [
            "CREATE TABLE tmpTokens (username VARCHAR, email VARCHAR, token VARCHAR, time VARCHAR)",
            "INSERT INTO tmpTokens VALUES "
            "('alice', 'ALICE@example.com', 'tok-1', '01/27/2022-23:52:12')",
        ],
    )
    tokens.close()

    alt_addresses = _create_sqlite(
        config / "alt_addresses.sqlite",
        [
            "CREATE TABLE unnamed (key TEXT PRIMARY KEY, value BLOB)",
            "INSERT INTO unnamed VALUES ('faucet', X'010203')",
        ],
    )
    alt_addresses.close()
    return root


def test_etl_pure_parsers() -> None:
    verified, at, actor = parse_rig_verified("yes@1700000000@admin")
    assert verified is True
    assert at == datetime.fromtimestamp(1700000000, tz=UTC)
    assert actor == "admin"
    assert parse_rig_verified("yes,1700000000,mod") == (
        True,
        datetime.fromtimestamp(1700000000, tz=UTC),
        "mod",
    )
    assert parse_rig_verified("No") == (False, None, None)
    assert parse_rig_verified(None) == (False, None, None)

    assert _parse_ip("127.0.0.1") == "127.0.0.1"
    assert _parse_ip("None") is None
    assert _parse_ip("not-ip") is None
    assert _parse_miner_password(base64.b64encode(b"1234")) == 1234
    assert _parse_miner_password(42) == 42
    assert _parse_miner_password(base64.b64encode(b"password")) is None


def test_sync_legacy_files_copies_and_validates_moderation_files(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    config = legacy / "config"
    (config / "notices").mkdir(parents=True)
    (config / "banned.txt").write_text("alice\n", encoding="utf-8")
    (config / "jailed.txt").write_text("chair\n", encoding="utf-8")
    (config / "whitelisted.txt").write_text("127.0.0.1\n", encoding="utf-8")
    (config / "whitelistedUsernames.txt").write_text("alice\n", encoding="utf-8")
    (config / "notices" / "ok.json").write_text('["x"]', encoding="utf-8")
    (config / "notices" / "bad.json").write_text("{bad", encoding="utf-8")
    legacy_dir = legacy
    target = tmp_path / "published"

    report = sync_legacy_files(legacy_dir, target)

    assert report.read == 6
    assert report.written == 5
    assert report.skipped == 1
    assert (target / "config" / "banned.txt").read_text(encoding="utf-8") == "alice\n"
    assert (target / "config" / "notices" / "ok.json").read_text(encoding="utf-8") == '["x"]'
    assert not (target / "config" / "notices" / "bad.json").exists()


def test_legacy_etl_rewrites_pool_reward_memo_identifiers(tmp_path: Path) -> None:
    etl = LegacyEtl(FakeDatabase(), tmp_path)  # type: ignore[arg-type]
    etl._pool_names = {"secret-pool-id": "Pool One"}

    assert (
        etl._sanitize_transaction_memo("pool reward secret-pool-id batch batch-1")
        == "pool reward Pool One batch batch-1"
    )
    assert (
        etl._sanitize_transaction_memo("pool reward unknown-id batch batch-2")
        == "pool reward unknown batch batch-2"
    )
    assert etl._sanitize_transaction_memo("thanks") == "thanks"


async def test_legacy_etl_refuses_non_empty_users_without_overwrite(tmp_path: Path) -> None:
    legacy_dir = _build_legacy_dir(tmp_path)
    database = FakeDatabase()
    database.connection.existing_users = 1
    etl = LegacyEtl(
        database,  # type: ignore[arg-type]
        legacy_dir,
        batch_size=2,
    )

    report = await etl.run(["users"])

    assert report.tables["users"].error is not None
    assert "not empty" in report.tables["users"].error
    assert database.connection.executemany_calls == []


async def test_legacy_etl_imports_all_tables_and_reports_skips(tmp_path: Path) -> None:
    legacy_dir = _build_legacy_dir(tmp_path)
    database = FakeDatabase()
    etl = LegacyEtl(
        database,  # type: ignore[arg-type]
        legacy_dir,
        batch_size=2,
    )

    report = await etl.run()

    for name, table in report.tables.items():
        assert table.error is None, f"{name}: {table.error}"
    assert report.tables["users"].read == 4
    assert report.tables["users"].written == 3
    assert report.tables["users"].skipped >= 2
    assert report.tables["transactions"].read == 4
    assert report.tables["transactions"].written == 2
    assert report.tables["transactions"].skipped == 2
    assert report.tables["chain_state"].written == 1
    assert report.tables["network_stats"].written == 1
    assert report.tables["temporary_tokens"].written == 1
    assert report.tables["alt_addresses"].written == 1

    calls = database.connection.executemany_calls
    user_rows = [row for query, rows in calls if "INTO users" in query for row in rows]
    alice = next(row for row in user_rows if row[0] == "alice")
    assert alice[2] == "alice@example.com"
    assert alice[4] == datetime(2022, 6, 20, 19, 26, 22, tzinfo=UTC)
    assert alice[5] is True
    assert alice[6] == datetime.fromtimestamp(1700000000, tz=UTC)
    assert alice[7] == "admin"
    assert alice[16] == 1234
    bob = next(row for row in user_rows if row[0] == "bob")
    assert bob[2] is None
    assert bob[4] == datetime(2021, 8, 23, tzinfo=UTC)
    carol = next(row for row in user_rows if row[0] == "carol")
    assert carol[3] == Decimal(0)

    tx_rows = [row for query, rows in calls if "INTO transactions" in query for row in rows]
    assert tx_rows[0][2] == Decimal("-2.5")
    assert tx_rows[0][3] == "transfer"
    assert tx_rows[1][2] == Decimal("1")
    assert tx_rows[1][3] == "reward"
    assert tx_rows[1][4] is None

    block_row = next(row for query, rows in calls if "INTO blocks" in query for row in rows)
    assert block_row[0] == "hash-1"

    chain_row = next(row for query, rows in calls if "INTO chain_state" in query for row in rows)
    assert chain_row == (123, "last-hash")

    chain_account = next(
        row for query, rows in calls if "INTO chain_accounts" in query for row in rows
    )
    assert chain_account == ("addr-1", "alice")

    price_row = next(row for query, rows in calls if "INTO price_history" in query for row in rows)
    assert price_row == (
        "xmg",
        datetime(2026, 12, 24, tzinfo=UTC).date(),
        1798070400,
        Decimal("0.00025"),
    )
