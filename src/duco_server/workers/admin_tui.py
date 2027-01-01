"""Command-driven Textual admin console with logs, connections and metrics panes."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import shlex
from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final, cast

from redis.asyncio import Redis as AsyncRedis
from rich.markup import escape
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Grid, Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    RichLog,
    Sparkline,
    Static,
)

from duco_server.config import get_admin_settings
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.db import Database
from duco_server.infra.firewall import Firewall
from duco_server.infra.logging_config import LOG_STREAM_NAME
from duco_server.infra.redis import create_redis_client
from duco_server.infra.repos.admin_metrics import AdminMetricsRepository
from duco_server.infra.repos.pools import (
    PoolRegistrationOutcome,
    PoolsRepository,
)
from duco_server.infra.repos.users import UserRepository
from duco_server.workers.admin_service import (
    AdminService,
    DashboardMetrics,
    ModerationSnapshot,
    format_amount,
    format_hashrate,
)

DEFAULT_REFRESH_INTERVAL_SECONDS: Final = 5.0
HISTORY_LENGTH: Final = 72
MAX_LOG_LINES: Final = 2500
MAX_LOG_TAIL_BYTES: Final = 256 * 1024
LOG_POLL_SECONDS: Final = 0.5
LOG_STREAM_BLOCK_MS: Final = 1000

_LEVELS: Final = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}
_LEVEL_COLORS: Final = {
    "DEBUG": "#94a3b8",
    "INFO": "#38bdf8",
    "WARNING": "#fbbf24",
    "ERROR": "#f87171",
    "CRITICAL": "#f43f5e",
}
_HELP_LINES: Final = (
    "help                              show this command list",
    "clear                             clear console output",
    "exit / quit                       close the admin TUI",
    "refresh                           reload metrics and connections",
    "metrics / dashboard               print full server metrics",
    "connections                       print live pool/miner connections",
    "pools                             list registered pools",
    "pool-add <id> <name> <host> <port> [hidden]",
    "pool-remove <identifier>",
    "pool-logout <identifier>",
    "firewall / fw                     list csf permanent/temporary bans",
    "fw-unban <ip> / unban-ip <ip>     unban IP/CIDR from firewall",
    "fw-tempban <ip>                   temporary firewall ban",
    "fw-ban <ip> / fw-permban <ip>     permanent firewall ban",
    "account <username>                inspect an account",
    "balance <username>                show an account balance",
    "top                               show richest accounts",
    "audit                             show recent audit entries",
    "ban <username> [reason...]        ban account and revoke sessions",
    "unban <username>                  unban account",
    "disconnect <username>             revoke all active sessions",
    "verify <username> / unverify <username>  (aliases setv / unsetv)",
    "jail <username> / unjail <username>",
    "whitelist-user <username> / unwhitelist-user <username>",
    "whitelist-ip <ip> / unwhitelist-ip <ip>",
    "moderation                        show jail/whitelist lists",
    "set-balance <username> <amount>   (alias set)",
    "logs [N]                          show last N log lines in console",
    "loglevel <ALL|DEBUG|INFO|WARNING|ERROR>  filter Logs pane",
    "clearlogs                         clear Logs pane",
)


class AdminTuiApp(App[None]):
    """Admin console synchronized with PostgreSQL, Redis and log file state."""

    TITLE = "DUCO Server Admin"
    SUB_TITLE = "Console · Logs · Connections · Metrics"

    CSS = """
    Screen {
        background: #0b1220;
        color: #dbeafe;
    }
    Header {
        background: #111827;
        color: #f8fafc;
    }
    Footer {
        background: #111827;
        color: #94a3b8;
    }
    #main-grid {
        layout: grid;
        grid-size: 2 2;
        grid-columns: 1fr 1fr;
        grid-rows: 1fr 1fr;
        grid-gutter: 1;
        padding: 1;
        height: 1fr;
    }
    .pane {
        border: round #3b4a5a;
        background: #0f172a;
        padding: 0 1;
    }
    .pane-title {
        height: 1;
        color: #93c5fd;
        text-style: bold;
        margin-bottom: 0;
    }
    #console-log, #logs-view {
        height: 1fr;
        background: #020617;
        margin-bottom: 0;
    }
    #prompt-row {
        height: 3;
        margin-top: 0;
    }
    #prompt-label {
        width: auto;
        height: 3;
        content-align: left middle;
        color: #4ade80;
        text-style: bold;
        margin-right: 1;
    }
    #command-input {
        width: 1fr;
        background: #020617;
        color: #f8fafc;
        border: tall #1e293b;
    }
    #command-input:focus {
        border: tall #38bdf8;
    }
    #connections-table {
        height: 1fr;
        background: #020617;
    }
    DataTable > .datatable--header {
        background: #1e293b;
        color: #f8fafc;
        text-style: bold;
    }
    DataTable > .datatable--cursor {
        background: #1d4ed8;
        color: #ffffff;
    }
    DataTable > .datatable--even-row {
        background: #0f172a;
    }
    DataTable > .datatable--odd-row {
        background: #111827;
    }
    #metrics-summary {
        height: auto;
        min-height: 8;
        padding: 0 1;
        color: #dbeafe;
    }
    #metrics-sparks {
        height: 4;
        margin-top: 0;
    }
    .spark-box {
        width: 1fr;
        height: 4;
        padding: 0 1;
    }
    .spark-label {
        height: 1;
        color: #94a3b8;
    }
    .metric-spark {
        height: 2;
    }
    """

    def __init__(
        self,
        service: AdminService,
        *,
        refresh_interval: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
        log_file: Path | None = None,
        redis: AsyncRedis | None = None,
    ) -> None:
        super().__init__()
        if refresh_interval < 0:
            raise ValueError("refresh interval must not be negative")
        self._service = service
        self._refresh_interval = refresh_interval
        self._log_file = log_file
        self._redis = redis
        self._log_filter = "ALL"
        self._log_lines: deque[str] = deque(maxlen=MAX_LOG_LINES)
        self._history: dict[str, deque[float]] = {
            "cpu": deque(maxlen=HISTORY_LENGTH),
            "ram": deque(maxlen=HISTORY_LENGTH),
            "connections": deque(maxlen=HISTORY_LENGTH),
            "miners": deque(maxlen=HISTORY_LENGTH),
            "hashrate": deque(maxlen=HISTORY_LENGTH),
        }

    def compose(self) -> ComposeResult:
        yield Header()
        with Grid(id="main-grid"):
            with Vertical(id="console-pane", classes="pane"):
                yield Static("Console", classes="pane-title")
                yield RichLog(
                    id="console-log",
                    wrap=True,
                    markup=True,
                    auto_scroll=True,
                )
                with Horizontal(id="prompt-row"):
                    yield Static("DUCO Server $", id="prompt-label")
                    yield Input(
                        placeholder="Type 'help' for commands, 'exit' to quit.",
                        id="command-input",
                    )
            with Vertical(id="logs-pane", classes="pane"):
                yield Static("Logs", id="logs-title", classes="pane-title")
                yield RichLog(
                    id="logs-view",
                    max_lines=MAX_LOG_LINES,
                    wrap=True,
                    markup=True,
                    auto_scroll=True,
                )
            with Vertical(id="connections-pane", classes="pane"):
                yield Static("Connections", id="connections-title", classes="pane-title")
                yield DataTable(id="connections-table")
            with Vertical(id="metrics-pane", classes="pane"):
                yield Static("Metrics", classes="pane-title")
                yield Static("Loading metrics...", id="metrics-summary")
                with Horizontal(id="metrics-sparks"):
                    for label, spark_id, color in (
                        ("CPU %", "cpu-spark", "#38bdf8"),
                        ("RAM %", "ram-spark", "#a78bfa"),
                        ("CONN", "connections-spark", "#34d399"),
                        ("HASH MH/s", "hashrate-spark", "#fbbf24"),
                    ):
                        with Vertical(classes="spark-box"):
                            yield Static(label, classes="spark-label")
                            yield Sparkline(
                                id=spark_id,
                                classes="metric-spark",
                                min_color=color,
                                max_color=color,
                            )
        yield Footer()

    async def on_mount(self) -> None:
        """Configure tables, print welcome, load state and start refresh loops."""
        table = self.query_one("#connections-table", DataTable)
        table.add_columns("Name", "Type", "IP", "Port", "Status", "Detail")
        self._write_console(
            "[bold #93c5fd]DUCO Server admin console[/]\n"
            "Type [bold]'help'[/] for commands, [bold]'exit'[/] to quit."
        )
        self.query_one("#command-input", Input).focus()
        await self._refresh_all()
        if self._refresh_interval > 0:
            self.set_interval(self._refresh_interval, self._schedule_refresh)
        self.run_worker(self._tail_logs(), group="log-tail", exclusive=True)

    def _schedule_refresh(self) -> None:
        self.run_worker(self._refresh_all(), group="console-refresh", exclusive=True)

    async def _refresh_all(self) -> None:
        await asyncio.gather(
            self._refresh_metrics(),
            self._refresh_connections(),
            return_exceptions=True,
        )

    async def _refresh_metrics(self) -> None:
        try:
            metrics = await self._service.dashboard_metrics()
            self._update_metrics(metrics)
        except NoMatches:
            return
        except Exception as exc:
            with contextlib.suppress(NoMatches):
                self._update_static(
                    "metrics-summary",
                    f"[red]Metrics error: {escape(str(exc))}[/]",
                )

    async def _refresh_connections(self) -> None:
        try:
            rows = await self._service.list_connections()
        except Exception as exc:
            with contextlib.suppress(NoMatches):
                self._update_static(
                    "connections-title",
                    f"[red]Connections error: {escape(str(exc))}[/]",
                )
            return
        try:
            table = self.query_one("#connections-table", DataTable)
        except NoMatches:
            return
        table.clear()
        for row in rows:
            table.add_row(
                row.name,
                row.kind,
                row.ip,
                row.port,
                row.status,
                row.detail,
            )
        table.refresh()
        self._update_static(
            "connections-title",
            f"Connections — {len(rows)} live (pool + miners)",
        )

    def _update_metrics(self, metrics: DashboardMetrics) -> None:
        self._history["cpu"].append(metrics.cpu_percent)
        self._history["ram"].append(metrics.ram_percent)
        self._history["connections"].append(float(metrics.gateway_connections))
        self._history["miners"].append(float(metrics.active_miners))
        self._history["hashrate"].append(metrics.total_hashrate / 1_000_000)

        self._update_static(
            "metrics-summary",
            f"CPU  {metrics.cpu_percent:5.1f}% {_bar(metrics.cpu_percent, '#38bdf8', 8)}\n"
            f"RAM  {metrics.ram_percent:5.1f}% {_bar(metrics.ram_percent, '#a78bfa', 8)}\n"
            f"Connections: [bold]{metrics.gateway_connections}[/] gateway / "
            f"[bold]{metrics.pool_connections}[/] pool   "
            f"Sessions: [bold]{metrics.active_sessions}[/]\n"
            f"Miners: [bold]{metrics.active_miners}[/]   "
            f"Hashrate: [bold]{format_hashrate(metrics.total_hashrate)}[/]\n"
            f"Blocks: [bold]{metrics.blocks}[/] (+{metrics.found_blocks} found)   "
            f"Users: [bold]{metrics.registered_users}[/] "
            f"({metrics.banned_users} banned / {metrics.verified_users} verified)\n"
            f"Pools: [bold]{metrics.pools_online}/{metrics.pools_total}[/]   "
            f"Balance: [bold]{format_amount(metrics.total_balance)} DUCO[/]\n"
            f"Tx: [bold]{metrics.transactions_total}[/] "
            f"({metrics.transactions_24h} / 24h)   "
            f"Updated {datetime.now(UTC).strftime('%H:%M:%S')} UTC",
        )
        for spark_id, key in (
            ("cpu-spark", "cpu"),
            ("ram-spark", "ram"),
            ("connections-spark", "connections"),
            ("hashrate-spark", "hashrate"),
        ):
            try:
                spark = self.query_one(f"#{spark_id}", Sparkline)
            except NoMatches:
                continue
            spark.data = list(self._history[key]) or [0.0]

    async def _tail_logs(self) -> None:
        try:
            log = self.query_one("#logs-view", RichLog)
        except NoMatches:
            return
        if self._redis is not None:
            await self._tail_redis_logs(log)
            return
        if self._log_file is None:
            log.write(
                "[yellow]No log source configured.[/] Start the gateway/worker with "
                "Redis enabled so their logs stream to the admin console."
            )
            return
        await self._tail_file_logs(log)

    async def _tail_redis_logs(self, log: RichLog) -> None:
        """Read the gateway/worker log stream published by RedisLogHandler."""
        redis = self._redis
        if redis is None:
            return
        last_id = "0-0"
        initialized = False
        warned = False
        while True:
            try:
                if not initialized:
                    recent = await redis.xrevrange(
                        LOG_STREAM_NAME,
                        max="+",
                        min="-",
                        count=MAX_LOG_LINES,
                    )
                    entries = list(reversed(recent or []))
                    lines = [
                        decoded
                        for _entry_id, fields in entries
                        if (decoded := _decode_stream_fields(fields))
                    ]
                    if lines:
                        self._append_log_lines(lines)
                    if entries:
                        last_id = _decode_entry_id(entries[-1][0])
                    initialized = True
                    warned = False
                else:
                    raw_response = await redis.xread(
                        {LOG_STREAM_NAME: last_id},
                        block=LOG_STREAM_BLOCK_MS,
                        count=MAX_LOG_LINES,
                    )
                    response = cast(
                        "list[tuple[object, list[tuple[object, dict[str, object]]]]] | None",
                        raw_response,
                    )
                    for _stream, stream_entries in response or []:
                        lines = [
                            decoded
                            for _entry_id, fields in stream_entries
                            if (decoded := _decode_stream_fields(fields))
                        ]
                        if lines:
                            self._append_log_lines(lines)
                        if stream_entries:
                            last_id = _decode_entry_id(stream_entries[-1][0])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not warned:
                    log.write(f"[yellow]Redis log stream unavailable:[/] {escape(str(exc))}")
                    warned = True
                if not initialized and self._log_file is not None:
                    await self._tail_file_logs(log)
                    return
                await asyncio.sleep(LOG_POLL_SECONDS)

    async def _tail_file_logs(self, log: RichLog) -> None:
        if self._log_file is None:
            return
        tailer = _LogTailer(self._log_file)
        warned = False
        while True:
            lines = tailer.read()
            if lines:
                warned = False
                self._append_log_lines(lines)
            elif not warned and not self._log_file.exists():
                log.write(f"[yellow]Waiting for log file:[/] {escape(str(self._log_file))}")
                warned = True
            await asyncio.sleep(LOG_POLL_SECONDS)

    def _append_log_lines(self, lines: Sequence[str]) -> None:
        log = self.query_one("#logs-view", RichLog)
        threshold = _threshold_for_filter(self._log_filter)
        for line in lines:
            self._log_lines.append(line)
            rendered = _render_log_line(line)
            if rendered is not None and rendered[0] >= threshold:
                log.write(rendered[1])
        self._update_logs_title()

    def _render_logs(self) -> None:
        log = self.query_one("#logs-view", RichLog)
        threshold = _threshold_for_filter(self._log_filter)
        log.clear()
        for line in self._log_lines:
            rendered = _render_log_line(line)
            if rendered is not None and rendered[0] >= threshold:
                log.write(rendered[1])
        self._update_logs_title()

    def _update_logs_title(self) -> None:
        with contextlib.suppress(NoMatches):
            self._update_static(
                "logs-title",
                f"Logs — filter {self._log_filter} ({len(self._log_lines)} lines)",
            )

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        """Execute a typed console command."""
        if event.input.id != "command-input":
            return
        text = event.value.strip()
        event.input.value = ""
        if text:
            await self._execute_command(text)

    async def _execute_command(self, text: str) -> None:
        self._write_console(f"[dim]DUCO Server $[/] {escape(text)}")
        try:
            parts = shlex.split(text, posix=True)
        except ValueError as exc:
            self._write_console(f"[red]Invalid command: {escape(str(exc))}[/]")
            return
        if not parts:
            return
        command = parts[0].lower()
        args = parts[1:]
        try:
            handled = await self._dispatch_command(command, args)
        except Exception as exc:
            self._write_console(f"[red]Error: {escape(str(exc))}[/]")
            return
        if not handled:
            self._write_console(
                f"[red]Unknown command:[/] {escape(command)}. Type 'help' for commands."
            )

    async def _dispatch_command(self, command: str, args: list[str]) -> bool:
        if command in {"help", "?"}:
            self._write_console("[bold #93c5fd]Commands:[/]")
            for line in _HELP_LINES:
                self._write_console(f"  {escape(line)}")
            return True
        if command == "clear":
            self.query_one("#console-log", RichLog).clear()
            return True
        if command in {"exit", "quit"}:
            self.exit()
            return True
        if command == "refresh":
            await self._refresh_all()
            self._write_console("Metrics and connections refreshed.")
            return True
        if command in {"metrics", "dashboard"}:
            await self._print_metrics()
            return True
        if command == "connections":
            await self._print_connections()
            return True
        if command == "pools":
            await self._print_pools()
            return True
        if command == "pool-add":
            await self._cmd_pool_add(args)
            return True
        if command == "pool-remove":
            await self._cmd_pool_remove(args)
            return True
        if command == "pool-logout":
            await self._cmd_pool_logout(args)
            return True
        if command in {"firewall", "fw", "fw-list"}:
            await self._print_firewall()
            return True
        if command in {"fw-unban", "unban-ip"}:
            await self._cmd_fw_unban(args)
            return True
        if command in {"fw-tempban", "fw-ban-temp"}:
            await self._cmd_fw_ban(args, permanent=False)
            return True
        if command in {"fw-ban", "fw-permban"}:
            await self._cmd_fw_ban(args, permanent=True)
            return True
        if command in {"account", "info"}:
            await self._cmd_account(args)
            return True
        if command == "balance":
            await self._cmd_balance(args)
            return True
        if command == "top":
            await self._cmd_top()
            return True
        if command == "audit":
            await self._cmd_audit()
            return True
        if command == "ban":
            await self._cmd_ban(args)
            return True
        if command == "unban":
            await self._cmd_unban(args)
            return True
        if command == "disconnect":
            await self._cmd_disconnect(args)
            return True
        if command in {"verify", "setv"}:
            await self._cmd_verify(args, verified=True)
            return True
        if command in {"unverify", "unsetv"}:
            await self._cmd_verify(args, verified=False)
            return True
        if command == "jail":
            await self._cmd_jail(args, jailed=True)
            return True
        if command == "unjail":
            await self._cmd_jail(args, jailed=False)
            return True
        if command == "whitelist-user":
            await self._cmd_whitelist_user(args, whitelisted=True)
            return True
        if command == "unwhitelist-user":
            await self._cmd_whitelist_user(args, whitelisted=False)
            return True
        if command == "whitelist-ip":
            await self._cmd_whitelist_ip(args, whitelisted=True)
            return True
        if command == "unwhitelist-ip":
            await self._cmd_whitelist_ip(args, whitelisted=False)
            return True
        if command == "moderation":
            self._cmd_moderation()
            return True
        if command in {"set-balance", "set"}:
            await self._cmd_set_balance(args)
            return True
        if command == "logs":
            self._cmd_logs(args)
            return True
        if command == "loglevel":
            self._cmd_loglevel(args)
            return True
        if command == "clearlogs":
            self._clear_logs()
            return True
        return False

    async def _print_metrics(self) -> None:
        metrics = await self._service.dashboard_metrics()
        self._update_metrics(metrics)
        self._write_console(
            f"Users: {metrics.registered_users} ({metrics.banned_users} banned, "
            f"{metrics.verified_users} verified)   "
            f"Balance: {format_amount(metrics.total_balance)} DUCO\n"
            f"Active miners: {metrics.active_miners}   "
            f"Hashrate: {format_hashrate(metrics.total_hashrate)}   "
            f"Blocks: {metrics.blocks} (+{metrics.found_blocks} found)\n"
            f"Pools: {metrics.pools_online}/{metrics.pools_total} online   "
            f"Pool connections: {metrics.pool_connections}   "
            f"Gateway connections: {metrics.gateway_connections}   "
            f"Sessions: {metrics.active_sessions}\n"
            f"Transactions: {metrics.transactions_total} "
            f"({metrics.transactions_24h} in 24h)\n"
            f"CPU: {metrics.cpu_percent:.1f}%   RAM: {metrics.ram_percent:.1f}%\n"
            f"Last block: {escape(metrics.last_block_hash)}"
        )

    async def _print_connections(self) -> None:
        rows = await self._service.list_connections()
        if not rows:
            self._write_console("No live connections.")
            return
        for row in rows:
            self._write_console(
                f"[bold]{escape(row.name)}[/] ({escape(row.kind)}) "
                f"{escape(row.ip)}:{escape(row.port)} [{escape(row.status)}] — "
                f"{escape(row.detail)}"
            )

    async def _print_pools(self) -> None:
        pools = await self._service.list_pools()
        if not pools:
            self._write_console("No pools registered.")
            return
        for pool in pools:
            host = pool.host or pool.ip or "-"
            port = "-" if pool.port is None else str(pool.port)
            cpu = "-" if pool.cpu is None else f"{pool.cpu:.1f}%"
            ram = "-" if pool.ram is None else f"{pool.ram:.1f}%"
            shown_identifier = (
                pool.identifier if pool.secret_configured else f"{pool.identifier[:2]}***"
            )
            self._write_console(
                f"[bold]{escape(shown_identifier)}[/] {escape(pool.name)} "
                f"{escape(host)}:{escape(port)} status={escape(pool.status)} "
                f"conn={pool.connections} cpu={cpu} ram={ram} "
                f"hidden={_yes_no(pool.hidden)} disabled={_yes_no(pool.disabled)}"
            )

    async def _cmd_pool_add(self, args: list[str]) -> None:
        if len(args) not in {4, 5}:
            self._write_console("[red]Usage:[/] pool-add <id> <name> <host> <port> [hidden]")
            return
        identifier, name, host, port_text = args[:4]
        try:
            port = int(port_text)
        except ValueError:
            self._write_console("[red]Port must be an integer[/]")
            return
        hidden = len(args) == 5 and args[4].lower() in {"1", "true", "yes"}
        added = await self._service.add_pool(
            identifier=identifier,
            name=name,
            host=host,
            port=port,
            hidden=hidden,
        )
        if added.outcome is PoolRegistrationOutcome.ALREADY_EXISTS:
            self._write_console(f"[red]Pool already exists:[/] {escape(identifier)}")
            return
        self._write_console(f"[green]Added pool[/] {escape(identifier)}")
        if added.secret:
            self._write_console(f"[yellow]Pool secret (shown once):[/] {escape(added.secret)}")
        await self._refresh_all()

    async def _cmd_pool_remove(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] pool-remove <identifier>")
            return
        removed = await self._service.remove_pool(args[0])
        if not removed:
            self._write_console(f"[red]Pool not found:[/] {escape(args[0])}")
            return
        self._write_console(f"[green]Removed pool[/] {escape(args[0])}")
        await self._refresh_all()

    async def _cmd_pool_logout(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] pool-logout <identifier>")
            return
        logged_out = await self._service.logout_pool(args[0])
        if not logged_out:
            self._write_console(f"[red]Pool not found:[/] {escape(args[0])}")
            return
        self._write_console(f"[green]Marked pool offline:[/] {escape(args[0])}")
        await self._refresh_all()

    async def _print_firewall(self) -> None:
        bans = await self._service.list_firewall_bans()
        if not bans:
            self._write_console("No firewall bans listed.")
            return
        self._write_console(f"Firewall bans: {len(bans)}")
        for ban in bans:
            expires = "-" if ban.expires_at is None else _format_timestamp(ban.expires_at)
            self._write_console(
                f"  {escape(ban.target):<24} {escape(ban.kind):<10} "
                f"{escape(ban.reason)[:80]}  expires={escape(expires)}"
            )

    async def _cmd_fw_unban(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] fw-unban <ip-or-cidr>")
            return
        unbanned = await self._service.unban_ip(args[0])
        if not unbanned:
            self._write_console(f"[red]Could not unban {escape(args[0])}[/]")
            return
        self._write_console(f"[green]Unbanned firewall IP[/] {escape(args[0])}")

    async def _cmd_fw_ban(self, args: list[str], *, permanent: bool) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] fw-ban <ip-or-cidr>")
            return
        banned = await self._service.ban_ip(args[0], permanent=permanent)
        if not banned:
            self._write_console(f"[yellow]IP {escape(args[0])} whitelisted/refused[/]")
            return
        label = "permanently" if permanent else "temporarily"
        self._write_console(f"[green]Banned {escape(args[0])} {label}[/]")

    async def _cmd_account(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] account <username>")
            return
        overview = await self._service.get_account(args[0])
        if overview is None:
            self._write_console(f"[red]User not found:[/] {escape(args[0])}")
            return
        record = overview.record
        status = "banned" if record.ban != 0 else "active"
        verified = "yes" if record.rig_verified else "no"
        created = "-" if record.created_at is None else _format_timestamp(record.created_at)
        self._write_console(
            f"Username: {escape(record.username)}   Status: {status}\n"
            f"Balance: {format_amount(record.balance)} DUCO   "
            f"Email: {escape(record.email or '-')}\n"
            f"Warnings: {record.warnings}   Trust: {record.trustscore}   "
            f"Verified: {verified}   Max miners: {record.max_miners}\n"
            f"Country: {escape(record.reg_country)}   "
            f"Jailed: {_yes_no(overview.jailed)}   "
            f"Whitelisted: {_yes_no(overview.whitelisted)}\n"
            f"Created: {created}   Version: {record.version}   "
            f"Ban reason: {escape(record.ban_reason)}\n"
            f"Indexed sessions: {overview.indexed_sessions}"
        )

    async def _cmd_balance(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] balance <username>")
            return
        overview = await self._service.get_account(args[0])
        if overview is None:
            self._write_console(f"[red]User not found:[/] {escape(args[0])}")
            return
        self._write_console(
            f"{escape(overview.record.username)}: {format_amount(overview.record.balance)} DUCO"
        )

    async def _cmd_top(self) -> None:
        metrics = await self._service.dashboard_metrics()
        if not metrics.top_users:
            self._write_console("No accounts.")
            return
        for user in metrics.top_users:
            self._write_console(
                f"{escape(user.username):<24} {format_amount(user.balance):>16} DUCO  "
                f"{'banned' if user.banned else 'active'}"
            )

    async def _cmd_audit(self) -> None:
        metrics = await self._service.dashboard_metrics()
        if not metrics.recent_audit:
            self._write_console("No audit entries.")
            return
        for entry in metrics.recent_audit:
            self._write_console(
                f"{_format_timestamp(entry.ts)}  {escape(entry.actor or '-')}  "
                f"{escape(entry.action)}  {escape(entry.target or '-')}"
            )

    async def _cmd_ban(self, args: list[str]) -> None:
        if not args:
            self._write_console("[red]Usage:[/] ban <username> [reason...]")
            return
        username = args[0]
        reason = " ".join(args[1:]).strip() or "banned via admin console"
        result = await self._service.ban_account(username, reason=reason)
        if not result.updated:
            self._write_console(f"[red]User not found:[/] {escape(username)}")
            return
        self._write_console(
            f"[green]Banned[/] {escape(username)}; revoked {result.revoked_sessions} session(s)"
        )
        await self._refresh_all()

    async def _cmd_unban(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] unban <username>")
            return
        updated = await self._service.unban_account(args[0])
        if not updated:
            self._write_console(f"[red]User not found:[/] {escape(args[0])}")
            return
        self._write_console(f"[green]Unbanned[/] {escape(args[0])}")
        await self._refresh_all()

    async def _cmd_disconnect(self, args: list[str]) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] disconnect <username>")
            return
        revoked = await self._service.disconnect_user(args[0])
        self._write_console(
            f"[green]Disconnected[/] {escape(args[0])}; revoked {revoked} session(s)"
        )

    async def _cmd_verify(self, args: list[str], *, verified: bool) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] verify|unverify <username>")
            return
        username = args[0]
        updated = (
            await self._service.verify_account(username)
            if verified
            else await self._service.unverify_account(username)
        )
        if not updated:
            self._write_console(f"[red]User not found:[/] {escape(username)}")
            return
        action = "Verified" if verified else "Unverified"
        self._write_console(f"[green]{action}[/] {escape(username)}")

    async def _cmd_jail(self, args: list[str], *, jailed: bool) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] jail|unjail <username>")
            return
        username = args[0]
        try:
            changed = (
                self._service.add_jailed(username)
                if jailed
                else self._service.remove_jailed(username)
            )
        except ValueError as exc:
            self._write_console(f"[red]Invalid username:[/] {escape(str(exc))}")
            return
        state = "jailed" if jailed else "unjailed"
        if changed:
            self._write_console(f"[green]{username} {state}[/]")
        else:
            self._write_console(f"[yellow]{escape(username)} already {state}[/]")

    async def _cmd_whitelist_user(self, args: list[str], *, whitelisted: bool) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] whitelist-user|unwhitelist-user <username>")
            return
        username = args[0]
        try:
            changed = (
                self._service.add_whitelisted_username(username)
                if whitelisted
                else self._service.remove_whitelisted_username(username)
            )
        except ValueError as exc:
            self._write_console(f"[red]Invalid username:[/] {escape(str(exc))}")
            return
        action = "Whitelisted" if whitelisted else "Unwhitelisted"
        if changed:
            self._write_console(f"[green]{action}[/] {escape(username)}")
        else:
            self._write_console(f"[yellow]No change for {escape(username)}[/]")

    async def _cmd_whitelist_ip(self, args: list[str], *, whitelisted: bool) -> None:
        if len(args) != 1:
            self._write_console("[red]Usage:[/] whitelist-ip|unwhitelist-ip <ip>")
            return
        ip = args[0]
        try:
            changed = (
                self._service.add_whitelisted_ip(ip)
                if whitelisted
                else self._service.remove_whitelisted_ip(ip)
            )
        except ValueError as exc:
            self._write_console(f"[red]Invalid IP:[/] {escape(str(exc))}")
            return
        action = "Whitelisted" if whitelisted else "Unwhitelisted"
        if changed:
            self._write_console(f"[green]{action}[/] {escape(ip)}")
        else:
            self._write_console(f"[yellow]No change for {escape(ip)}[/]")

    def _cmd_moderation(self) -> None:
        lists = self._service.moderation_lists()
        self._write_console(_moderation_text(lists))

    async def _cmd_set_balance(self, args: list[str]) -> None:
        if len(args) != 2:
            self._write_console("[red]Usage:[/] set <username> <amount>")
            return
        username, raw = args
        try:
            amount = Decimal(raw)
        except InvalidOperation:
            self._write_console("[red]Amount must be a number[/]")
            return
        if not amount.is_finite() or amount < 0:
            self._write_console("[red]Amount must be non-negative[/]")
            return
        updated = await self._service.set_balance(username, amount)
        if not updated:
            self._write_console(f"[red]User not found:[/] {escape(username)}")
            return
        self._write_console(
            f"[green]Set balance[/] {escape(username)} = {format_amount(amount)} DUCO"
        )
        await self._refresh_all()

    def _cmd_logs(self, args: list[str]) -> None:
        limit = 20
        if args:
            try:
                limit = max(1, min(MAX_LOG_LINES, int(args[0])))
            except ValueError:
                self._write_console("[red]Usage:[/] logs [N]")
                return
        lines = list(self._log_lines)[-limit:]
        if not lines:
            self._write_console("No log lines buffered.")
            return
        for line in lines:
            rendered = _render_log_line(line)
            if rendered is not None:
                self._write_console(rendered[1])

    def _cmd_loglevel(self, args: list[str]) -> None:
        if len(args) != 1 or args[0].upper() not in {"ALL", *_LEVELS}:
            self._write_console("[red]Usage:[/] loglevel <ALL|DEBUG|INFO|WARNING|ERROR>")
            return
        self._log_filter = args[0].upper()
        self._render_logs()
        self._write_console(f"Log filter set to [bold]{self._log_filter}[/]")

    def _clear_logs(self) -> None:
        self._log_lines.clear()
        self.query_one("#logs-view", RichLog).clear()
        self._update_logs_title()
        self._write_console("Logs pane cleared.")

    def _write_console(self, markup: str) -> None:
        try:
            self.query_one("#console-log", RichLog).write(Text.from_markup(markup))
        except NoMatches:
            print(markup)

    def _update_static(self, widget_id: str, markup: str) -> None:
        self.query_one(f"#{widget_id}", Static).update(Text.from_markup(markup))


class _LogTailer:
    """Incrementally read a growing/rotated UTF-8 log file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0
        self._partial = b""
        self._initialized = False

    def read(self) -> list[str]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if not self._initialized or size < self._offset:
            self._initialized = True
            self._offset = max(0, size - MAX_LOG_TAIL_BYTES)
            self._partial = b""
        try:
            with self.path.open("rb") as handle:
                handle.seek(self._offset)
                chunk = handle.read()
                self._offset = handle.tell()
        except OSError:
            return []
        data = self._partial + chunk
        parts = data.split(b"\n")
        self._partial = parts.pop() if parts else b""
        return [
            part.decode("utf-8", errors="replace").rstrip("\r") for part in parts if part.strip()
        ]


def _decode_entry_id(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _decode_stream_fields(fields: object) -> str | None:
    if not isinstance(fields, dict):
        return None
    raw = fields.get("line")
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _threshold_for_filter(value: str) -> int:
    if value == "ALL":
        return 0
    return _LEVELS.get(value, 0)


def _render_log_line(line: str) -> tuple[int, str] | None:
    stripped = line.strip()
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except ValueError:
        return (20, escape(stripped))
    if not isinstance(payload, dict):
        return (20, escape(stripped))
    level = str(payload.get("level", "INFO")).upper()
    numeric = _LEVELS.get(level, 20)
    color = _LEVEL_COLORS.get(level, "#38bdf8")
    timestamp = str(payload.get("timestamp", ""))
    time_part = timestamp[11:19] if len(timestamp) >= 19 else timestamp
    component = str(payload.get("component") or payload.get("logger") or "")
    message = str(payload.get("message", ""))
    correlation = str(payload.get("correlation_id") or "")
    extras = {
        key: value
        for key, value in payload.items()
        if key
        not in {
            "timestamp",
            "level",
            "component",
            "logger",
            "message",
            "correlation_id",
            "exception",
            "stack",
        }
    }
    text = (
        f"[dim]{escape(time_part)}[/] [{color}]{level:<8}[/] "
        f"[bold #cbd5e1]{escape(component)}[/] {escape(message)}"
    )
    if correlation:
        text += f" [dim]corr={escape(correlation[:8])}[/]"
    if extras:
        pairs = " ".join(f"{key}={value}" for key, value in extras.items())
        text += f" [dim]{escape(pairs)}[/]"
    exception = payload.get("exception")
    if exception:
        first_line = str(exception).splitlines()[0]
        text += f" [red]{escape(first_line)}[/]"
    return (numeric, text)


def _bar(percent: float, color: str, width: int = 8) -> str:
    clamped = max(0.0, min(100.0, percent))
    filled = round(clamped / 100 * width)
    return f"[{color}]{'█' * filled}[/][#1e293b]{'░' * (width - filled)}[/]"


def _moderation_text(lists: ModerationSnapshot) -> str:
    jailed = ", ".join(lists.jailed) or "-"
    users = ", ".join(lists.whitelisted_usernames) or "-"
    ips = ", ".join(lists.whitelisted_ips) or "-"
    return (
        f"Jailed ({len(lists.jailed)}): {escape(jailed)}\n"
        f"Whitelisted users ({len(lists.whitelisted_usernames)}): {escape(users)}\n"
        f"Whitelisted IPs ({len(lists.whitelisted_ips)}): {escape(ips)}"
    )


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _format_timestamp(value: datetime) -> str:
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return normalized.strftime("%Y-%m-%d %H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    """Build the TUI argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.admin_tui",
        description="Command-driven Textual admin console for the Duino-Coin master server.",
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=DEFAULT_REFRESH_INTERVAL_SECONDS,
        help="seconds between automatic metrics/connections refreshes (0 disables)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="fallback JSON log file if the Redis log stream is unavailable",
    )
    return parser


async def run_admin_tui(
    *,
    refresh_interval: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
    log_file: Path | None = None,
) -> None:
    """Connect to PostgreSQL/Redis and run the Textual application."""
    settings = get_admin_settings()
    resolved_log = log_file
    if resolved_log is None and settings.log_file:
        resolved_log = Path(settings.log_file)
    database = await Database.connect(settings.database_url)
    try:
        redis = create_redis_client(settings.redis_url)
        try:
            from duco_server.gateway.balance_cache import BalanceCache

            service = AdminService(
                users=UserRepository(database),
                pools=PoolsRepository(database),
                sessions=SessionStore(redis),
                metrics=AdminMetricsRepository(database),
                firewall=Firewall.from_environment(),
                balances=BalanceCache(redis),
            )
            app = AdminTuiApp(
                service,
                refresh_interval=refresh_interval,
                log_file=resolved_log,
                redis=redis,
            )
            await app.run_async()
        finally:
            await redis.aclose()
    finally:
        await database.close()


def main(argv: Sequence[str] | None = None) -> None:
    """Parse arguments and launch the admin TUI."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.refresh_interval < 0:
        parser.error("--refresh-interval must not be negative")
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(
        run_admin_tui(
            refresh_interval=args.refresh_interval,
            log_file=args.log_file,
        )
    )


if __name__ == "__main__":
    main()
