"""Tests for the command-driven Textual admin console."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from textual.widgets import DataTable, Input, RichLog, Sparkline, Static

from duco_server.infra.firewall import FirewallBan
from duco_server.infra.repos.admin_metrics import (
    AuditEntry,
    DashboardDBStats,
    MinerConnectionRow,
    TopUserMetric,
)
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
    records: dict[str, UserAdminRecord] = field(default_factory=dict)
    ban_calls: list[dict[str, Any]] = field(default_factory=list)
    verify_calls: list[tuple[str, bool, str]] = field(default_factory=list)
    balance_calls: list[tuple[str, Decimal, str]] = field(default_factory=list)

    async def get_admin_profile(self, username: str) -> UserAdminRecord | None:
        return self.records.get(username)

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
        self.records[username] = UserAdminRecord(
            username=record.username,
            balance=record.balance,
            ban=1 if banned else 0,
            ban_reason=reason if banned else "None",
            version=record.version + 1,
            email=record.email,
            warnings=record.warnings,
            trustscore=record.trustscore,
            rig_verified=record.rig_verified,
            reg_country=record.reg_country,
            max_miners=record.max_miners,
            created_at=record.created_at,
            last_seen=record.last_seen,
        )
        return True

    async def set_rig_verified(
        self,
        username: str,
        *,
        verified: bool,
        actor: str,
    ) -> bool:
        self.verify_calls.append((username, verified, actor))
        return username in self.records

    async def set_balance(
        self,
        username: str,
        balance: Decimal,
        *,
        actor: str,
    ) -> bool:
        self.balance_calls.append((username, balance, actor))
        return username in self.records


@dataclass
class FakeSessions:
    counts: dict[str, int] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    active_sessions: int = 3
    active_connections: int = 4

    async def count_user_sessions(self, username: str) -> int:
        return self.counts.get(username, 0)

    async def revoke_user_sessions(self, username: str) -> int:
        self.revoked.append(username)
        return self.counts.pop(username, 0)

    async def count_active_sessions(self) -> int:
        return self.active_sessions

    async def active_connection_count(self) -> int:
        return self.active_connections


@dataclass
class FakePools:
    summaries: list[PoolSummary] = field(default_factory=list)
    add_calls: list[dict[str, Any]] = field(default_factory=list)
    remove_calls: list[str] = field(default_factory=list)
    logout_calls: list[str] = field(default_factory=list)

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
        secret_hash: str | None = None,
    ) -> PoolRegistrationOutcome:
        self.add_calls.append(
            {
                "identifier": identifier,
                "name": name,
                "host": host,
                "port": port,
                "hidden": hidden,
                "secret_hash": secret_hash,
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
                secret_configured=secret_hash is not None,
            )
        )
        return PoolRegistrationOutcome.CREATED

    async def remove_pool(self, identifier: str) -> bool:
        self.remove_calls.append(identifier)
        before = len(self.summaries)
        self.summaries = [pool for pool in self.summaries if pool.identifier != identifier]
        return len(self.summaries) < before

    async def logout_pool(self, identifier: str) -> bool:
        self.logout_calls.append(identifier)
        return any(pool.identifier == identifier for pool in self.summaries)


@dataclass
class FakeMetrics:
    miners: tuple[MinerConnectionRow, ...] = ()

    async def snapshot(self) -> DashboardDBStats:
        return DashboardDBStats(
            registered_users=10,
            banned_users=1,
            verified_users=4,
            total_balance=Decimal("137.75"),
            active_miners=2,
            total_hashrate=3_400_000.0,
            blocks=42,
            found_blocks=8,
            transactions_total=6,
            transactions_24h=6,
            pools_total=2,
            pools_online=1,
            pool_connections=5,
            last_block_hash="abc123",
            history_users=(1, 2, 3),
            history_miners=(1, 1, 2),
            history_blocks=(1, 2, 3),
            top_users=(TopUserMetric("alice", Decimal("125.5"), False),),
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
        return self.miners


@dataclass
class FakeModeration:
    jailed: list[str] = field(default_factory=list)
    whitelisted_users: list[str] = field(default_factory=list)
    whitelisted_ips: list[str] = field(default_factory=list)

    def list_jailed(self) -> tuple[str, ...]:
        return tuple(self.jailed)

    def list_whitelisted_usernames(self) -> tuple[str, ...]:
        return tuple(self.whitelisted_users)

    def list_whitelisted_ips(self) -> tuple[str, ...]:
        return tuple(self.whitelisted_ips)

    def add_jailed(self, username: str) -> bool:
        self.jailed.append(username)
        return True

    def remove_jailed(self, username: str) -> bool:
        if username in self.jailed:
            self.jailed.remove(username)
            return True
        return False

    def add_whitelisted_username(self, username: str) -> bool:
        self.whitelisted_users.append(username)
        return True

    def remove_whitelisted_username(self, username: str) -> bool:
        if username in self.whitelisted_users:
            self.whitelisted_users.remove(username)
            return True
        return False

    def add_whitelisted_ip(self, ip: str) -> bool:
        self.whitelisted_ips.append(ip)
        return True

    def remove_whitelisted_ip(self, ip: str) -> bool:
        if ip in self.whitelisted_ips:
            self.whitelisted_ips.remove(ip)
            return True
        return False


@dataclass
class FakeFirewall:
    bans: list[FirewallBan] = field(default_factory=list)
    calls: list[tuple[str, str, bool]] = field(default_factory=list)

    def list_bans(self) -> tuple[FirewallBan, ...]:
        return tuple(self.bans)

    def unban(self, ip: str) -> bool:
        self.calls.append(("unban", ip, False))
        self.bans = [ban for ban in self.bans if ban.target != ip]
        return True

    def temporary_ban(self, ip: str) -> bool:
        self.calls.append(("temp", ip, False))
        return True

    def perm_ban(self, ip: str) -> bool:
        self.calls.append(("perm", ip, True))
        return True


def _service(
    *,
    users: FakeUsers | None = None,
    sessions: FakeSessions | None = None,
    pools: FakePools | None = None,
    metrics: FakeMetrics | None = None,
    moderation: FakeModeration | None = None,
    firewall: FakeFirewall | None = None,
) -> tuple[AdminService, FakeUsers, FakeSessions, FakePools]:
    user_repo = users or FakeUsers(
        records={
            "alice": UserAdminRecord(
                username="alice",
                balance=Decimal("12.5000000000"),
                ban=0,
                ban_reason="None",
                version=2,
                email="alice@example.com",
                warnings=1,
                trustscore=5,
                rig_verified=True,
                reg_country="AR",
                max_miners=3,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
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
                secret_configured=True,
            ),
        ]
    )
    metrics_repo = metrics or FakeMetrics()
    service = AdminService(
        users=user_repo,  # type: ignore[arg-type]
        pools=pool_repo,  # type: ignore[arg-type]
        sessions=session_store,  # type: ignore[arg-type]
        moderation=(moderation or FakeModeration()),  # type: ignore[arg-type]
        metrics=metrics_repo,  # type: ignore[arg-type]
        firewall=(firewall or FakeFirewall()),  # type: ignore[arg-type]
    )
    return service, user_repo, session_store, pool_repo


def _console_text(app: AdminTuiApp) -> str:
    return "\n".join(line.text for line in app.query_one("#console-log", RichLog).lines)


async def _command(app: AdminTuiApp, pilot: Any, command: str) -> None:
    command_input = app.query_one("#command-input", Input)
    command_input.value = command
    command_input.focus()
    await pilot.press("enter")
    await pilot.pause()


def test_parser_and_interval_validation() -> None:
    args = build_parser().parse_args([])
    assert args.refresh_interval == DEFAULT_REFRESH_INTERVAL_SECONDS
    service, _, _, _ = _service()
    with pytest.raises(ValueError, match="refresh interval"):
        AdminTuiApp(service, refresh_interval=-1)


async def test_tui_loads_pools_and_account_overview() -> None:
    service, _, _, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        table = app.query_one("#connections-table", DataTable)
        assert table.row_count == 1
        row = table.get_row_at(0)
        assert str(row[0]) == "Pool One"
        assert str(row[2]) == "pool.example"
        assert str(row[4]) == "True"

        await _command(app, pilot, "account alice")
        content = _console_text(app)
        assert "Username: alice" in content
        assert "Balance: 12.5 DUCO" in content
        assert "Status: active" in content
        assert "Indexed sessions: 2" in content
        assert "Email: alice@example.com" in content

        await _command(app, pilot, "pools")
        assert "pool-1 Pool One pool.example:2811 status=True" in _console_text(app)


async def test_tui_ban_revokes_sessions_and_disconnect_updates_live_state() -> None:
    service, users, sessions, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _command(app, pilot, "account alice")
        await _command(app, pilot, "ban alice multi-account")

        assert users.ban_calls == [
            {
                "username": "alice",
                "banned": True,
                "reason": "multi-account",
                "actor": "admin-tui",
            }
        ]
        assert sessions.revoked == ["alice"]
        await _command(app, pilot, "account alice")
        content = _console_text(app)
        assert "Status: banned" in content
        assert "Indexed sessions: 0" in content

        sessions.counts["alice"] = 3
        await _command(app, pilot, "disconnect alice")
        assert sessions.revoked == ["alice", "alice"]
        assert "revoked 3 session(s)" in _console_text(app)


async def test_tui_unban_and_missing_user_flow() -> None:
    service, users, _, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _command(app, pilot, "account missing")
        assert "User not found: missing" in _console_text(app)

        await _command(app, pilot, "unban alice")
        assert users.ban_calls[-1]["banned"] is False
        await _command(app, pilot, "account alice")
        assert "Status: active" in _console_text(app)


async def test_tui_adds_removes_and_logs_out_pools() -> None:
    service, _, _, pools = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _command(app, pilot, 'pool-add pool-2 "Pool Two" 127.0.0.1 2812 yes')
        assert len(pools.add_calls) == 1
        added = pools.add_calls[0]
        assert added["identifier"] == "pool-2"
        assert added["name"] == "Pool Two"
        assert added["host"] == "127.0.0.1"
        assert added["port"] == 2812
        assert added["hidden"] is True
        assert str(added["secret_hash"]).startswith("sha256$")
        assert "Pool secret (shown once):" in _console_text(app)
        table = app.query_one("#connections-table", DataTable)
        assert table.row_count == 2

        await _command(app, pilot, "pool-add pool-3 Bad 127.0.0.1 not-a-port")
        assert len(pools.add_calls) == 1
        assert "Port must be an integer" in _console_text(app)

        await _command(app, pilot, "pool-remove pool-1")
        assert pools.remove_calls == ["pool-1"]
        await _command(app, pilot, "pool-logout pool-2")
        assert pools.logout_calls == ["pool-2"]


async def test_tui_validation_and_unknown_commands() -> None:
    service, _, _, _ = _service()
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _command(app, pilot, "account")
        assert "Usage: account <username>" in _console_text(app)
        await _command(app, pilot, "ban")
        assert "Usage: ban <username>" in _console_text(app)
        await _command(app, pilot, "set alice not-a-number")
        assert "Amount must be a number" in _console_text(app)
        await _command(app, pilot, "nonsense-command")
        assert "Unknown command:" in _console_text(app)
        await _command(app, pilot, "help")
        assert "set-balance <username> <amount>" in _console_text(app)


async def test_tui_moderation_verify_whitelist_and_balance_commands() -> None:
    moderation = FakeModeration()
    service, users, _, _ = _service(moderation=moderation)
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _command(app, pilot, "verify alice")
        await _command(app, pilot, "unverify alice")
        assert users.verify_calls == [
            ("alice", True, "admin-tui"),
            ("alice", False, "admin-tui"),
        ]
        await _command(app, pilot, "jail alice")
        await _command(app, pilot, "whitelist-user alice")
        await _command(app, pilot, "whitelist-ip 127.0.0.1")
        await _command(app, pilot, "set alice 20.5")
        assert users.balance_calls == [("alice", Decimal("20.5"), "admin-tui")]
        assert moderation.jailed == ["alice"]
        assert moderation.whitelisted_users == ["alice"]
        assert moderation.whitelisted_ips == ["127.0.0.1"]
        await _command(app, pilot, "moderation")
        content = _console_text(app)
        assert "Jailed (1): alice" in content
        assert "Whitelisted IPs (1): 127.0.0.1" in content


async def test_tui_firewall_commands() -> None:
    firewall = FakeFirewall(
        bans=[
            FirewallBan("192.0.2.10", "permanent", "abuse"),
            FirewallBan(
                "198.51.100.7",
                "temporary",
                "brute force",
                datetime(2026, 12, 31, 13, 0, tzinfo=UTC),
            ),
        ]
    )
    service, _, _, _ = _service(firewall=firewall)
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await _command(app, pilot, "firewall")
        content = _console_text(app)
        assert "Firewall bans: 2" in content
        assert "192.0.2.10" in content
        assert "198.51.100.7" in content

        await _command(app, pilot, "fw-unban 192.0.2.10")
        assert firewall.calls[-1] == ("unban", "192.0.2.10", False)
        await _command(app, pilot, "fw-tempban 203.0.113.5")
        assert firewall.calls[-1] == ("temp", "203.0.113.5", False)
        await _command(app, pilot, "fw-ban 203.0.113.6")
        assert firewall.calls[-1] == ("perm", "203.0.113.6", True)


async def test_tui_metrics_connections_top_and_audit_commands() -> None:
    miner = MinerConnectionRow(
        threadid="thread-1",
        username="alice",
        ip="127.0.0.1",
        pool="rs-node-1",
        hashrate=2_500_000.0,
        accepted=50,
        rejected=1,
    )
    metrics = FakeMetrics(miners=(miner,))
    service, _, _, _ = _service(metrics=metrics)
    app = AdminTuiApp(service, refresh_interval=0)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        summary = str(app.query_one("#metrics-summary", Static).content)
        assert "10" in summary
        assert "3.40 MH/s" in summary
        assert "137.75 DUCO" in summary
        table = app.query_one("#connections-table", DataTable)
        assert table.row_count == 2
        assert list(app.query_one("#cpu-spark", Sparkline).data or [])

        await _command(app, pilot, "metrics")
        content = _console_text(app)
        assert "Active miners: 2" in content
        assert "Transactions: 6" in content
        await _command(app, pilot, "connections")
        assert "thread-1 (miner) 127.0.0.1:-" in _console_text(app)
        await _command(app, pilot, "top")
        assert "alice" in _console_text(app)
        await _command(app, pilot, "audit")
        assert "ban" in _console_text(app)
