"""Tests for command-console logs, metrics and realtime log tailing."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from redis import Redis
from textual.widgets import DataTable, Input, RichLog, Sparkline, Static

from duco_server.infra.logging_config import (
    LOG_STREAM_NAME,
    JsonFormatter,
    RedisLogHandler,
    configure_logging,
)
from duco_server.infra.repos.admin_metrics import (
    AuditEntry,
    DashboardDBStats,
    MinerConnectionRow,
    TopUserMetric,
)
from duco_server.infra.repos.pools import PoolRegistrationOutcome, PoolSummary
from duco_server.infra.repos.users import UserAdminRecord
from duco_server.workers.admin_service import AdminService
from duco_server.workers.admin_tui import AdminTuiApp, _LogTailer, _render_log_line


@dataclass
class FakeUsers:
    async def get_admin_profile(self, username: str) -> UserAdminRecord | None:
        del username
        return None

    async def get_admin_record(self, username: str) -> UserAdminRecord | None:
        del username
        return None

    async def set_ban(
        self,
        username: str,
        *,
        banned: bool,
        reason: str,
        actor: str,
    ) -> bool:
        del username, banned, reason, actor
        return False


@dataclass
class FakeSessions:
    async def count_user_sessions(self, username: str) -> int:
        del username
        return 0

    async def revoke_user_sessions(self, username: str) -> int:
        del username
        return 0

    async def count_active_sessions(self) -> int:
        return 4

    async def active_connection_count(self) -> int:
        return 7


@dataclass
class FakePools:
    async def list_pools(self) -> tuple[PoolSummary, ...]:
        return (
            PoolSummary(
                identifier="pool-1",
                name="Pool One",
                host="pool.example",
                ip=None,
                port=2811,
                status="True",
                hidden=False,
                cpu=12.5,
                ram=42.0,
                connections=5,
                lastsync=datetime(2026, 12, 31, 12, 0, tzinfo=UTC),
                disabled=False,
            ),
        )

    async def add_pool(self, **kwargs: object) -> PoolRegistrationOutcome:
        del kwargs
        return PoolRegistrationOutcome.CREATED

    async def remove_pool(self, identifier: str) -> bool:
        del identifier
        return True

    async def logout_pool(self, identifier: str) -> bool:
        del identifier
        return True


@dataclass
class FakeMetrics:
    async def snapshot(self) -> DashboardDBStats:
        return DashboardDBStats(
            registered_users=10,
            banned_users=1,
            verified_users=4,
            total_balance=Decimal("100"),
            active_miners=3,
            total_hashrate=2_500_000.0,
            blocks=55,
            found_blocks=9,
            transactions_total=100,
            transactions_24h=12,
            pools_total=2,
            pools_online=1,
            pool_connections=5,
            last_block_hash="abc123",
            history_users=(4, 7, 10),
            history_miners=(1, 2, 3),
            history_blocks=(2, 4, 3),
            top_users=(TopUserMetric("alice", Decimal("12.5"), False),),
            recent_audit=(
                AuditEntry(
                    datetime(2026, 12, 31, 12, 0, tzinfo=UTC),
                    "admin",
                    "ban",
                    "bob",
                    "{}",
                ),
            ),
        )

    async def list_miner_connections(self) -> tuple[MinerConnectionRow, ...]:
        return (
            MinerConnectionRow(
                threadid="thread-1",
                username="alice",
                ip="127.0.0.1",
                pool="rs-node-1",
                hashrate=2_500_000.0,
                accepted=50,
                rejected=1,
            ),
        )


@dataclass
class FakeModeration:
    def list_jailed(self) -> tuple[str, ...]:
        return ()

    def list_whitelisted_usernames(self) -> tuple[str, ...]:
        return ()

    def list_whitelisted_ips(self) -> tuple[str, ...]:
        return ()


def _service() -> AdminService:
    return AdminService(
        users=FakeUsers(),  # type: ignore[arg-type]
        pools=FakePools(),  # type: ignore[arg-type]
        sessions=FakeSessions(),  # type: ignore[arg-type]
        moderation=FakeModeration(),  # type: ignore[arg-type]
        metrics=FakeMetrics(),  # type: ignore[arg-type]
    )


def _console_text(app: AdminTuiApp) -> str:
    return "\n".join(line.text for line in app.query_one("#console-log", RichLog).lines)


async def _command(app: AdminTuiApp, pilot: Any, command: str) -> None:
    command_input = app.query_one("#command-input", Input)
    command_input.value = command
    command_input.focus()
    await pilot.press("enter")
    await pilot.pause()


async def test_command_console_metrics_sparklines_and_connections() -> None:
    app = AdminTuiApp(_service(), refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        summary = str(app.query_one("#metrics-summary", Static).content)
        assert "CPU" in summary
        assert "RAM" in summary
        assert "2.50 MH/s" in summary
        assert "55" in summary
        assert "10" in summary
        assert "100.0 DUCO" in summary or "100 DUCO" in summary
        table = app.query_one("#connections-table", DataTable)
        assert table.row_count == 2
        assert table.get_row_at(0)[0] == "Pool One"
        assert table.get_row_at(1)[0] == "thread-1"
        assert list(app.query_one("#cpu-spark", Sparkline).data or [])
        assert list(app.query_one("#ram-spark", Sparkline).data or [])
        assert list(app.query_one("#connections-spark", Sparkline).data or [])
        assert list(app.query_one("#hashrate-spark", Sparkline).data or [])

        await _command(app, pilot, "metrics")
        console = _console_text(app)
        assert "Active miners: 3" in console
        assert "Hashrate: 2.50 MH/s" in console
        assert "Pools: 1/2 online" in console
        assert "Transactions: 100" in console
        await _command(app, pilot, "connections")
        assert "Pool One (pool)" in _console_text(app)
        assert "thread-1 (miner)" in _console_text(app)
        await _command(app, pilot, "top")
        assert "alice" in _console_text(app)
        await _command(app, pilot, "audit")
        assert "ban" in _console_text(app)


async def test_realtime_log_tail_append_filter_logs_and_clear(tmp_path: Path) -> None:
    log_file = tmp_path / "duco.log"
    log_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-31T12:00:00+00:00",
                "level": "INFO",
                "component": "gateway",
                "message": "hello",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    app = AdminTuiApp(_service(), refresh_interval=0, log_file=log_file)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await asyncio.sleep(0.7)
        await pilot.pause()
        assert len(app._log_lines) == 1
        log_view = app.query_one("#logs-view", RichLog)
        assert len(log_view.lines) >= 1

        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "timestamp": "2026-12-31T12:00:01+00:00",
                        "level": "ERROR",
                        "component": "worker",
                        "message": "boom",
                    }
                )
                + "\n"
            )
        await asyncio.sleep(0.8)
        await pilot.pause()
        assert len(app._log_lines) == 2
        assert len(log_view.lines) >= 2

        await _command(app, pilot, "loglevel ERROR")
        assert len(log_view.lines) == 1
        assert "ERROR" in str(app.query_one("#logs-title", Static).content)
        await _command(app, pilot, "logs 10")
        console = _console_text(app)
        assert "hello" in console
        assert "boom" in console

        await _command(app, pilot, "clearlogs")
        assert len(app._log_lines) == 0
        assert len(log_view.lines) == 0


def test_log_tailer_reads_append_and_rotates(tmp_path: Path) -> None:
    path = tmp_path / "app.log"
    path.write_text("one\ntwo\npart", encoding="utf-8")
    tailer = _LogTailer(path)
    assert tailer.read() == ["one", "two"]
    with path.open("a", encoding="utf-8") as handle:
        handle.write("ial\nthree\n")
    assert tailer.read() == ["partial", "three"]
    path.write_text("new\n", encoding="utf-8")
    assert tailer.read() == ["new"]


def test_render_log_line_formats_json_and_rejects_missing() -> None:
    rendered = _render_log_line(
        json.dumps(
            {
                "timestamp": "2026-12-31T12:00:00+00:00",
                "level": "ERROR",
                "component": "gateway",
                "message": "bad [markup]",
                "correlation_id": "abcdef123456",
                "command": "SEND",
            }
        )
    )
    assert rendered is not None
    assert rendered[0] == 40
    assert "gateway" in rendered[1]
    assert "bad [markup]" not in rendered[1]
    assert "corr=abcdef12" in rendered[1]
    assert "command=SEND" in rendered[1]
    assert _render_log_line("   ") is None


def test_configure_logging_writes_json_to_log_file(tmp_path: Path) -> None:
    path = tmp_path / "duco.log"
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    try:
        configure_logging("INFO", log_file=str(path))
        assert len(root.handlers) == 2
        logging.getLogger("duco_server.test").info("file check")
        for handler in root.handlers:
            handler.flush()
        payload = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        assert payload["message"] == "file check"
    finally:
        root.handlers.clear()
        root.handlers.extend(old_handlers)
        root.setLevel(old_level)


def test_redis_log_handler_publishes_json_lines() -> None:
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    class FakeRedis:
        def xadd(
            self,
            name: str,
            fields: dict[str, Any],
            *,
            maxlen: int | None = None,
            approximate: bool | None = None,
        ) -> str:
            calls.append(
                (
                    name,
                    fields,
                    {"maxlen": maxlen, "approximate": approximate},
                )
            )
            return "1-0"

        def close(self) -> None:
            return None

    handler = RedisLogHandler(
        "redis://unused:6379/0",
        client_factory=lambda: cast(Redis, FakeRedis()),
    )
    handler.setFormatter(JsonFormatter())
    record = logging.LogRecord(
        "duco_server.test",
        logging.INFO,
        __file__,
        1,
        "hello redis",
        (),
        None,
    )
    try:
        handler.emit(record)
        deadline = time.monotonic() + 2.0
        while not calls and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        handler.close()
    assert len(calls) == 1
    name, fields, options = calls[0]
    assert name == LOG_STREAM_NAME
    assert options["approximate"] is True
    assert options["maxlen"] == 5000
    payload = json.loads(fields["line"])
    assert payload["message"] == "hello redis"
    assert payload["level"] == "INFO"


class FakeLogRedis:
    """Minimal async Redis stream fake for the TUI log tailer."""

    def __init__(self, entries: list[tuple[str, dict[str, str]]]) -> None:
        self.entries = entries
        self.pending: list[tuple[str, dict[str, str]]] = []

    async def xrevrange(
        self,
        name: str,
        *,
        max: str = "+",
        min: str = "-",
        count: int | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        del max, min, count
        assert name == LOG_STREAM_NAME
        return list(reversed(self.entries))

    async def xread(
        self,
        streams: dict[str, str],
        *,
        block: int | None = None,
        count: int | None = None,
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]] | None:
        del streams, block, count
        if self.pending:
            return [(LOG_STREAM_NAME, [self.pending.pop(0)])]
        await asyncio.sleep(0.02)
        return None


async def test_tui_tails_redis_log_stream() -> None:
    line = json.dumps(
        {
            "timestamp": "2026-12-31T12:00:00+00:00",
            "level": "INFO",
            "component": "gateway",
            "message": "client connected",
        }
    )
    fake = FakeLogRedis([("1-0", {"line": line})])
    app = AdminTuiApp(
        _service(),
        refresh_interval=0,
        redis=cast(Any, fake),
    )

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await asyncio.sleep(0.1)
        await pilot.pause()
        assert len(app._log_lines) == 1
        assert "client connected" in app._log_lines[0]
        fake.pending.append(
            (
                "2-0",
                {
                    "line": json.dumps(
                        {
                            "timestamp": "2026-12-31T12:00:01+00:00",
                            "level": "WARNING",
                            "component": "worker",
                            "message": "synced",
                        }
                    )
                },
            )
        )
        await asyncio.sleep(0.15)
        await pilot.pause()
        assert len(app._log_lines) == 2
        assert "synced" in app._log_lines[1]
        await _command(app, pilot, "loglevel WARNING")
        log_view = app.query_one("#logs-view", RichLog)
        assert len(log_view.lines) == 1
