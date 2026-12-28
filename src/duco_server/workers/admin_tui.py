"""Textual TUI for live master-server administration."""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
)

from duco_server.config import get_admin_settings
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.db import Database
from duco_server.infra.redis import create_redis_client
from duco_server.infra.repos.pools import (
    PoolRegistrationOutcome,
    PoolsRepository,
    PoolSummary,
)
from duco_server.infra.repos.users import UserRepository
from duco_server.workers.admin_service import AdminService, format_amount

DEFAULT_REFRESH_INTERVAL_SECONDS: Final = 5.0


class AdminTuiApp(App[None]):
    """Admin dashboard synchronized with the gateway's PostgreSQL and Redis state."""

    TITLE = "Duino-Coin Admin"
    SUB_TITLE = "Live master-server administration"
    CSS = """
    #account-lookup, #account-actions, #pools-actions, #pool-form {
        height: auto;
    }
    #username-input, #ban-reason, #pool-form Input {
        width: 1fr;
    }
    #account-summary {
        height: auto;
        padding: 1;
    }
    #pools-table, #activity-log {
        height: 1fr;
    }
    """

    def __init__(
        self,
        service: AdminService,
        *,
        refresh_interval: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
    ) -> None:
        super().__init__()
        if refresh_interval < 0:
            raise ValueError("refresh interval must not be negative")
        self._service = service
        self._refresh_interval = refresh_interval
        self._pool_identifiers: list[str] = []

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="accounts-tab"):
            with TabPane("Accounts", id="accounts-tab"), Vertical():
                with Horizontal(id="account-lookup"):
                    yield Input(placeholder="Username", id="username-input")
                    yield Button("Load", id="load-account", variant="primary")
                yield Static("Load an account to inspect it", id="account-summary")
                with Horizontal(id="account-actions"):
                    yield Input(placeholder="Ban reason", id="ban-reason")
                    yield Button("Ban", id="ban-account", variant="error")
                    yield Button("Unban", id="unban-account")
                    yield Button(
                        "Disconnect",
                        id="disconnect-account",
                        variant="warning",
                    )
            with TabPane("Pools", id="pools-tab"), Vertical():
                with Horizontal(id="pool-form"):
                    yield Input(placeholder="Identifier", id="pool-id-input")
                    yield Input(placeholder="Name", id="pool-name-input")
                    yield Input(placeholder="Host", id="pool-host-input")
                    yield Input(placeholder="Port", id="pool-port-input")
                    yield Checkbox("Hidden", id="pool-hidden")
                    yield Button("Add", id="add-pool", variant="primary")
                with Horizontal(id="pools-actions"):
                    yield Button("Refresh", id="refresh-pools", variant="primary")
                    yield Button(
                        "Remove selected",
                        id="remove-pool",
                        variant="error",
                    )
                yield DataTable(id="pools-table")
            with TabPane("Activity", id="activity-tab"):
                yield RichLog(id="activity-log")
        yield Footer()

    async def on_mount(self) -> None:
        """Configure the pool table, load it and start periodic refreshes."""
        table = self.query_one("#pools-table", DataTable)
        table.add_columns(
            "identifier",
            "name",
            "host",
            "port",
            "status",
            "connections",
            "hidden",
            "disabled",
            "last sync",
        )
        await self._refresh_pools()
        if self._refresh_interval > 0:
            self.set_interval(self._refresh_interval, self._schedule_pools_refresh)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        """Route button presses to account, moderation and pool actions."""
        button_id = event.button.id
        if button_id == "load-account":
            await self._load_account()
        elif button_id == "ban-account":
            await self._ban_account()
        elif button_id == "unban-account":
            await self._unban_account()
        elif button_id == "disconnect-account":
            await self._disconnect_account()
        elif button_id == "refresh-pools":
            await self._refresh_pools()
        elif button_id == "add-pool":
            await self._add_pool()
        elif button_id == "remove-pool":
            await self._remove_pool()

    def _schedule_pools_refresh(self) -> None:
        self.run_worker(
            self._refresh_pools(),
            group="pools-refresh",
            exclusive=True,
        )

    async def _load_account(self) -> None:
        username = self._username()
        if not username:
            self.notify("Enter a username", severity="warning")
            return
        try:
            overview = await self._service.get_account(username)
        except Exception as exc:
            self._report_error("Load account", exc)
            return

        summary = self.query_one("#account-summary", Static)
        if overview is None:
            summary.update(f"User not found: {username}")
            return

        record = overview.record
        status = "banned" if record.ban != 0 else "active"
        summary.update(
            f"Username: {record.username}\n"
            f"Balance: {format_amount(record.balance)}\n"
            f"Status: {status}\n"
            f"Ban reason: {record.ban_reason}\n"
            f"Version: {record.version}\n"
            f"Indexed sessions: {overview.indexed_sessions}"
        )
        self._write_activity(f"Loaded account {record.username}")

    async def _ban_account(self) -> None:
        username = self._username()
        reason = self.query_one("#ban-reason", Input).value.strip()
        if not username:
            self.notify("Enter a username", severity="warning")
            return
        if not reason:
            self.notify("Enter a ban reason", severity="warning")
            return
        try:
            result = await self._service.ban_account(username, reason=reason)
        except Exception as exc:
            self._report_error("Ban account", exc)
            return
        if not result.updated:
            self._write_activity(f"Ban failed: user not found: {username}")
            self.notify(f"User not found: {username}", severity="error")
            return
        self._write_activity(f"Banned {username}; revoked {result.revoked_sessions} session(s)")
        self.notify(f"Banned {username}")
        await self._load_account()

    async def _unban_account(self) -> None:
        username = self._username()
        if not username:
            self.notify("Enter a username", severity="warning")
            return
        try:
            updated = await self._service.unban_account(username)
        except Exception as exc:
            self._report_error("Unban account", exc)
            return
        if not updated:
            self._write_activity(f"Unban failed: user not found: {username}")
            self.notify(f"User not found: {username}", severity="error")
            return
        self._write_activity(f"Unbanned {username}")
        self.notify(f"Unbanned {username}")
        await self._load_account()

    async def _disconnect_account(self) -> None:
        username = self._username()
        if not username:
            self.notify("Enter a username", severity="warning")
            return
        try:
            revoked = await self._service.disconnect_user(username)
        except Exception as exc:
            self._report_error("Disconnect account", exc)
            return
        self._write_activity(f"Disconnected {username}; revoked {revoked} session(s)")
        self.notify(f"Revoked {revoked} session(s) for {username}")
        await self._load_account()

    async def _refresh_pools(self) -> None:
        try:
            summaries = await self._service.list_pools()
        except Exception as exc:
            self._report_error("Refresh pools", exc)
            return
        table = self.query_one("#pools-table", DataTable)
        table.clear()
        self._pool_identifiers = [pool.identifier for pool in summaries]
        for pool in summaries:
            table.add_row(*_pool_row(pool))
        table.refresh()

    async def _add_pool(self) -> None:
        identifier = self.query_one("#pool-id-input", Input).value.strip()
        name = self.query_one("#pool-name-input", Input).value
        host = self.query_one("#pool-host-input", Input).value
        port_text = self.query_one("#pool-port-input", Input).value.strip()
        hidden = self.query_one("#pool-hidden", Checkbox).value
        try:
            port = int(port_text)
        except ValueError:
            self.notify("Port must be an integer", severity="error")
            return
        try:
            outcome = await self._service.add_pool(
                identifier=identifier,
                name=name,
                host=host,
                port=port,
                hidden=hidden,
            )
        except Exception as exc:
            self._report_error("Add pool", exc)
            return
        if outcome is PoolRegistrationOutcome.ALREADY_EXISTS:
            self._write_activity(f"Add pool failed: identifier exists: {identifier}")
            self.notify(f"Pool already exists: {identifier}", severity="error")
            return
        self._write_activity(f"Added pool {identifier}")
        self.notify(f"Added pool {identifier}")
        await self._refresh_pools()

    async def _remove_pool(self) -> None:
        table = self.query_one("#pools-table", DataTable)
        row_index = table.cursor_row
        if not self._pool_identifiers or not 0 <= row_index < len(self._pool_identifiers):
            self.notify("Select a pool to remove", severity="warning")
            return
        identifier = self._pool_identifiers[row_index]
        try:
            removed = await self._service.remove_pool(identifier)
        except Exception as exc:
            self._report_error("Remove pool", exc)
            return
        if not removed:
            self._write_activity(f"Remove pool failed: not found: {identifier}")
            self.notify(f"Pool not found: {identifier}", severity="error")
            return
        self._write_activity(f"Removed pool {identifier}")
        self.notify(f"Removed pool {identifier}")
        await self._refresh_pools()

    def _username(self) -> str:
        return self.query_one("#username-input", Input).value.strip()

    def _write_activity(self, message: str) -> None:
        timestamp = datetime.now(UTC).strftime("%H:%M:%S")
        self.query_one("#activity-log", RichLog).write(f"{timestamp} {message}")

    def _report_error(self, action: str, exc: Exception) -> None:
        self._write_activity(f"{action} failed: {exc}")
        self.notify(f"{action} failed: {exc}", severity="error")


def _pool_row(pool: PoolSummary) -> tuple[str, ...]:
    host = pool.host or pool.ip or "-"
    port = "-" if pool.port is None else str(pool.port)
    lastsync = "-" if pool.lastsync is None else _format_timestamp(pool.lastsync)
    return (
        pool.identifier,
        pool.name,
        host,
        port,
        pool.status,
        str(pool.connections),
        _yes_no(pool.hidden),
        _yes_no(pool.disabled),
        lastsync,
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
        description="Live Textual admin dashboard for the Duino-Coin master server.",
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=DEFAULT_REFRESH_INTERVAL_SECONDS,
        help="seconds between automatic pool refreshes (0 disables auto-refresh)",
    )
    return parser


async def run_admin_tui(*, refresh_interval: float = DEFAULT_REFRESH_INTERVAL_SECONDS) -> None:
    """Connect to PostgreSQL/Redis and run the Textual application."""
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        redis = create_redis_client(settings.redis_url)
        try:
            service = AdminService(
                users=UserRepository(database),
                pools=PoolsRepository(database),
                sessions=SessionStore(redis),
            )
            app = AdminTuiApp(service, refresh_interval=refresh_interval)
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
    asyncio.run(run_admin_tui(refresh_interval=args.refresh_interval))


if __name__ == "__main__":
    main()
