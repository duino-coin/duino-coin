"""Tests for the live Textual admin TUI."""

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

import pytest
from textual.widgets import Checkbox, DataTable, Input, Static, TabbedContent

from duco_server.infra.repos.pools import PoolRegistrationOutcome, PoolSummary
from duco_server.infra.repos.users import UserAdminRecord
from duco_server.workers.admin_service import AdminService
from duco_server.workers.admin_tui import (
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    AdminTuiApp,
    build_parser,
)


@dataclass
class FakeUsers:
    """User repository fake with mutable admin records."""

    records: dict[str, UserAdminRecord] = field(default_factory=dict)
    ban_calls: list[dict[str, Any]] = field(default_factory=list)

    async def get_admin_record(self, username: str) -> UserAdminRecord | None:
        return self.records.get(username)

    async def set_ban(
        self,
        username: str,
        *,
        banned: bool,
        reason: str,
        actor: str,
    ) -> bool:
        self.ban_calls.append(
            {
                "username": username,
                "banned": banned,
                "reason": reason,
                "actor": actor,
            }
        )
        record = self.records.get(username)
        if record is None:
            return False
        self.records[username] = replace(
            record,
            ban=1 if banned else 0,
            ban_reason=reason if banned else "None",
            version=record.version + 1,
        )
        return True


@dataclass
class FakeSessions:
    """Session store fake tracking indexed sessions and revocations."""

    counts: dict[str, int] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)

    async def count_user_sessions(self, username: str) -> int:
        return self.counts.get(username, 0)

    async def revoke_user_sessions(self, username: str) -> int:
        self.revoked.append(username)
        return self.counts.pop(username, 0)


@dataclass
class FakePools:
    """Pools repository fake with mutable pool rows."""

    summaries: list[PoolSummary] = field(default_factory=list)
    add_calls: list[dict[str, Any]] = field(default_factory=list)
    remove_calls: list[str] = field(default_factory=list)

    async def list_pools(self) -> tuple[PoolSummary, ...]:
        return tuple(self.summaries)

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool,
    ) -> PoolRegistrationOutcome:
        self.add_calls.append(
            {
                "identifier": identifier,
                "name": name,
                "host": host,
                "port": port,
                "hidden": hidden,
            }
        )
        if any(pool.identifier == identifier for pool in self.summaries):
            return PoolRegistrationOutcome.ALREADY_EXISTS
        self.summaries.append(
            PoolSummary(
                identifier=identifier,
                name=name,
                host=host,
                ip=None,
                port=port,
                status="False",
                hidden=hidden,
                cpu=None,
                ram=None,
                connections=0,
                lastsync=None,
                disabled=False,
            )
        )
        return PoolRegistrationOutcome.CREATED

    async def remove_pool(self, identifier: str) -> bool:
        self.remove_calls.append(identifier)
        before = len(self.summaries)
        self.summaries = [pool for pool in self.summaries if pool.identifier != identifier]
        return len(self.summaries) < before


def _service(
    *,
    users: FakeUsers | None = None,
    sessions: FakeSessions | None = None,
    pools: FakePools | None = None,
) -> tuple[AdminService, FakeUsers, FakeSessions]:
    user_repo = users or FakeUsers(
        records={
            "alice": UserAdminRecord(
                username="alice",
                balance=Decimal("12.5000000000"),
                ban=0,
                ban_reason="None",
                version=2,
            )
        }
    )
    session_store = sessions or FakeSessions(counts={"alice": 2})
    pool_repo = pools or FakePools(
        summaries=[
            PoolSummary(
                identifier="pool-1",
                name="Pool One",
                host="pool.example",
                ip=None,
                port=2811,
                status="True",
                hidden=False,
                cpu=10.0,
                ram=20.0,
                connections=5,
                lastsync=None,
                disabled=False,
            ),
        ]
    )
    service = AdminService(
        users=user_repo,  # type: ignore[arg-type]
        pools=pool_repo,  # type: ignore[arg-type]
        sessions=session_store,  # type: ignore[arg-type]
    )
    return service, user_repo, session_store


def test_parser_and_interval_validation() -> None:
    args = build_parser().parse_args([])
    assert args.refresh_interval == DEFAULT_REFRESH_INTERVAL_SECONDS
    service, _, _ = _service()
    with pytest.raises(ValueError, match="refresh interval"):
        AdminTuiApp(service, refresh_interval=-1)


async def test_tui_loads_pools_and_account_overview() -> None:
    service, _, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.query_one("#pools-table", DataTable)
        assert table.row_count == 1
        row = table.get_row_at(0)
        assert str(row[0]) == "pool-1"
        assert str(row[2]) == "pool.example"

        app.query_one("#username-input", Input).value = "alice"
        await pilot.click("#load-account")
        await pilot.pause()

        content = str(app.query_one("#account-summary", Static).content)
        assert "Username: alice" in content
        assert "Balance: 12.5" in content
        assert "Status: active" in content
        assert "Indexed sessions: 2" in content


async def test_tui_ban_revokes_sessions_and_disconnect_updates_live_state() -> None:
    service, users, sessions = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#username-input", Input).value = "alice"
        app.query_one("#ban-reason", Input).value = "multi-account"
        await pilot.click("#ban-account")
        await pilot.pause()

        assert users.ban_calls == [
            {
                "username": "alice",
                "banned": True,
                "reason": "multi-account",
                "actor": "admin-tui",
            }
        ]
        assert sessions.revoked == ["alice"]
        content = str(app.query_one("#account-summary", Static).content)
        assert "Status: banned" in content
        assert "Indexed sessions: 0" in content

        sessions.counts["alice"] = 3
        await pilot.click("#disconnect-account")
        await pilot.pause()
        assert sessions.revoked == ["alice", "alice"]


async def test_tui_unban_and_missing_user_flow() -> None:
    service, users, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#username-input", Input).value = "missing"
        await pilot.click("#load-account")
        await pilot.pause()
        assert "User not found: missing" in str(app.query_one("#account-summary", Static).content)

        app.query_one("#username-input", Input).value = "alice"
        await pilot.click("#unban-account")
        await pilot.pause()
        assert users.ban_calls[-1]["banned"] is False
        assert "Status: active" in str(app.query_one("#account-summary", Static).content)


async def test_tui_adds_and_removes_pools() -> None:
    service, _, _ = _service()
    pools = service._pools  # type: ignore[attr-defined]
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one(TabbedContent).active = "pools-tab"
        await pilot.pause()

        app.query_one("#pool-id-input", Input).value = "pool-2"
        app.query_one("#pool-name-input", Input).value = "Pool Two"
        app.query_one("#pool-host-input", Input).value = "127.0.0.1"
        app.query_one("#pool-port-input", Input).value = "2812"
        app.query_one("#pool-hidden", Checkbox).value = True
        await pilot.click("#add-pool")
        await pilot.pause()

        assert pools.add_calls == [
            {
                "identifier": "pool-2",
                "name": "Pool Two",
                "host": "127.0.0.1",
                "port": 2812,
                "hidden": True,
            }
        ]
        table = app.query_one("#pools-table", DataTable)
        assert table.row_count == 2

        app.query_one("#pool-port-input", Input).value = "not-a-port"
        await pilot.click("#add-pool")
        await pilot.pause()
        assert len(pools.add_calls) == 1

        table.cursor_coordinate = (0, 0)
        await pilot.click("#remove-pool")
        await pilot.pause()
        assert pools.remove_calls == ["pool-1"]
        assert table.row_count == 1


async def test_tui_validation_and_error_notifications(monkeypatch: Any) -> None:
    service, _, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)
    notifications: list[tuple[str, str]] = []

    def fake_notify(message: str, *, severity: str = "information") -> None:
        notifications.append((message, severity))

    monkeypatch.setattr(app, "notify", fake_notify)

    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#load-account")
        await pilot.click("#ban-account")
        await pilot.click("#unban-account")
        await pilot.click("#disconnect-account")
        await pilot.pause()

        app.query_one("#username-input", Input).value = "alice"
        await pilot.click("#ban-account")
        await pilot.pause()

        assert ("Enter a username", "warning") in notifications
        assert ("Enter a ban reason", "warning") in notifications
