"""Shared operations for the admin CLI and TUI."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import psutil

from duco_server.domain.accounts import validate_username
from duco_server.domain.pools import (
    build_pool_registration_request,
    generate_pool_secret,
    hash_pool_secret,
    validate_pool_identifier,
)
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.firewall import Firewall, FirewallBan
from duco_server.infra.moderation_lists import ModerationFiles
from duco_server.infra.repos.admin_metrics import (
    AdminMetricsRepository,
    AuditEntry,
    DashboardDBStats,
    MinerConnectionRow,
    TopUserMetric,
)
from duco_server.infra.repos.pools import (
    PoolRegistrationOutcome,
    PoolsRepository,
    PoolSummary,
)
from duco_server.infra.repos.users import UserAdminRecord, UserRepository


@dataclass(frozen=True, slots=True)
class AccountOverview:
    """Account state shown in the TUI, including live session index size."""

    record: UserAdminRecord
    indexed_sessions: int
    jailed: bool = False
    whitelisted: bool = False


@dataclass(frozen=True, slots=True)
class ModerationSnapshot:
    """Current legacy moderation file lists."""

    jailed: tuple[str, ...] = ()
    whitelisted_usernames: tuple[str, ...] = ()
    whitelisted_ips: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ConnectionRow:
    """One row in the live Connections pane (pool or miner)."""

    name: str
    kind: str
    ip: str
    port: str
    status: str
    detail: str


@dataclass(frozen=True, slots=True)
class DashboardMetrics:
    """Combined PostgreSQL, Redis and host metrics for the live dashboard."""

    cpu_percent: float = 0.0
    ram_percent: float = 0.0
    registered_users: int = 0
    banned_users: int = 0
    verified_users: int = 0
    total_balance: Decimal = Decimal("0")
    active_miners: int = 0
    total_hashrate: float = 0.0
    blocks: int = 0
    found_blocks: int = 0
    transactions_total: int = 0
    transactions_24h: int = 0
    pools_total: int = 0
    pools_online: int = 0
    pool_connections: int = 0
    gateway_connections: int = 0
    active_sessions: int = 0
    last_block_hash: str = "Unknown"
    history_users: tuple[int, ...] = ()
    history_miners: tuple[int, ...] = ()
    history_blocks: tuple[int, ...] = ()
    top_users: tuple[TopUserMetric, ...] = ()
    recent_audit: tuple[AuditEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class BanActionResult:
    """Outcome of a ban change, including sessions revoked for live sync."""

    updated: bool
    revoked_sessions: int = 0


@dataclass(frozen=True, slots=True)
class PoolAddResult:
    """Outcome of adding a pool plus the one-time generated pool secret."""

    outcome: PoolRegistrationOutcome
    secret: str | None = None


class AdminService:
    """Moderation and inspection operations shared with the live server state."""

    def __init__(
        self,
        *,
        users: UserRepository,
        pools: PoolsRepository,
        sessions: SessionStore,
        moderation: ModerationFiles | None = None,
        metrics: AdminMetricsRepository | None = None,
        firewall: Firewall | None = None,
        balances: Any | None = None,
    ) -> None:
        self._users = users
        self._pools = pools
        self._sessions = sessions
        self._moderation = moderation or ModerationFiles()
        self._metrics = metrics
        self._firewall = firewall
        self._balances = balances

    async def list_firewall_bans(self) -> tuple[FirewallBan, ...]:
        """Return csf permanent and temporary bans when configured."""
        if self._firewall is None:
            return ()
        return await asyncio.to_thread(self._firewall.list_bans)

    async def unban_ip(self, ip: str) -> bool:
        """Remove an IP/CIDR from the firewall deny lists."""
        if self._firewall is None:
            raise RuntimeError("firewall backend is not configured")
        return await asyncio.to_thread(self._firewall.unban, ip)

    async def ban_ip(self, ip: str, *, permanent: bool) -> bool:
        """Ban an IP through csf; whitelisted IPs are refused."""
        if self._firewall is None:
            raise RuntimeError("firewall backend is not configured")
        if permanent:
            return await asyncio.to_thread(self._firewall.perm_ban, ip)
        return await asyncio.to_thread(self._firewall.temporary_ban, ip)

    async def get_account(self, username: str) -> AccountOverview | None:
        """Load an account and its live indexed session count."""
        validated = validate_username(username)
        profile_loader = getattr(self._users, "get_admin_profile", None)
        if callable(profile_loader):
            record: UserAdminRecord | None = await profile_loader(validated)
        else:
            record = await self._users.get_admin_record(validated)
        if record is None:
            return None
        indexed_sessions = await self._sessions.count_user_sessions(validated)
        lists = self.moderation_lists()
        return AccountOverview(
            record=record,
            indexed_sessions=indexed_sessions,
            jailed=validated in lists.jailed,
            whitelisted=validated in lists.whitelisted_usernames,
        )

    def moderation_lists(self) -> ModerationSnapshot:
        """Read current jail and whitelist files."""
        return ModerationSnapshot(
            jailed=self._moderation.list_jailed(),
            whitelisted_usernames=self._moderation.list_whitelisted_usernames(),
            whitelisted_ips=self._moderation.list_whitelisted_ips(),
        )

    async def dashboard_metrics(self) -> DashboardMetrics:
        """Collect host, database and Redis metrics for the live dashboard."""
        db_stats = DashboardDBStats()
        if self._metrics is not None:
            db_stats = await self._metrics.snapshot()
        cpu_percent, ram_percent = await asyncio.to_thread(_read_system_usage)
        gateway_connections = 0
        active_sessions = 0
        count_sessions = getattr(self._sessions, "count_active_sessions", None)
        if callable(count_sessions):
            try:
                active_sessions = int(await count_sessions())
            except Exception:
                active_sessions = 0
        count_connections = getattr(self._sessions, "active_connection_count", None)
        if callable(count_connections):
            try:
                gateway_connections = int(await count_connections())
            except Exception:
                gateway_connections = 0
        return DashboardMetrics(
            cpu_percent=cpu_percent,
            ram_percent=ram_percent,
            registered_users=db_stats.registered_users,
            banned_users=db_stats.banned_users,
            verified_users=db_stats.verified_users,
            total_balance=db_stats.total_balance,
            active_miners=db_stats.active_miners,
            total_hashrate=db_stats.total_hashrate,
            blocks=db_stats.blocks,
            found_blocks=db_stats.found_blocks,
            transactions_total=db_stats.transactions_total,
            transactions_24h=db_stats.transactions_24h,
            pools_total=db_stats.pools_total,
            pools_online=db_stats.pools_online,
            pool_connections=db_stats.pool_connections,
            gateway_connections=gateway_connections,
            active_sessions=active_sessions,
            last_block_hash=db_stats.last_block_hash,
            history_users=db_stats.history_users,
            history_miners=db_stats.history_miners,
            history_blocks=db_stats.history_blocks,
            top_users=db_stats.top_users,
            recent_audit=db_stats.recent_audit,
        )

    async def list_connections(self) -> tuple[ConnectionRow, ...]:
        """Return live pool and active miner session rows for the TUI."""
        pools = await self._pools.list_pools()
        rows: list[ConnectionRow] = []
        for pool in pools:
            cpu = "-" if pool.cpu is None else f"{pool.cpu:.1f}%"
            ram = "-" if pool.ram is None else f"{pool.ram:.1f}%"
            rows.append(
                ConnectionRow(
                    name=pool.name,
                    kind="pool",
                    ip=pool.host or pool.ip or "-",
                    port="-" if pool.port is None else str(pool.port),
                    status=pool.status,
                    detail=f"{pool.connections} conn ? CPU {cpu} ? RAM {ram}",
                )
            )
        if self._metrics is not None:
            miners: tuple[MinerConnectionRow, ...] = await self._metrics.list_miner_connections()
            for miner in miners:
                rows.append(
                    ConnectionRow(
                        name=miner.threadid,
                        kind="miner",
                        ip=miner.ip or "-",
                        port="-",
                        status="active",
                        detail=(
                            f"{miner.username} ? {format_hashrate(miner.hashrate)} ? "
                            f"{miner.accepted} ok/{miner.rejected} bad ? "
                            f"{miner.pool or '-'}"
                        ),
                    )
                )
        return tuple(rows)

    async def set_balance(
        self,
        username: str,
        balance: Decimal,
        *,
        actor: str = "admin-tui",
    ) -> bool:
        """Set a user's balance through the repository with audit logging."""
        validated = validate_username(username)
        setter: Any = getattr(self._users, "set_balance", None)
        if not callable(setter):
            raise RuntimeError("user repository does not support balance changes")
        result: bool = await setter(validated, balance, actor=actor)
        if result and self._balances is not None:
            with contextlib.suppress(Exception):
                await self._balances.invalidate(validated)
        return result

    async def logout_pool(self, identifier: str) -> bool:
        """Mark a pool offline through the repository."""
        validated = validate_pool_identifier(identifier)
        return await self._pools.logout_pool(validated)

    async def ban_account(
        self,
        username: str,
        *,
        reason: str,
        actor: str = "admin-tui",
    ) -> BanActionResult:
        """Revoke sessions first, then ban so no live session survives a failure."""
        validated = validate_username(username)
        last_error: Exception | None = None
        revoked = 0
        for attempt in range(3):
            try:
                revoked = await self._sessions.revoke_user_sessions(validated)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.05)
        if last_error is not None:
            raise RuntimeError("failed to revoke active sessions before ban") from last_error
        updated = await self._users.set_ban(
            validated,
            banned=True,
            reason=reason,
            actor=actor,
        )
        if not updated:
            return BanActionResult(updated=False)
        return BanActionResult(updated=True, revoked_sessions=revoked)

    async def unban_account(
        self,
        username: str,
        *,
        actor: str = "admin-tui",
    ) -> bool:
        """Clear a user's ban flag."""
        validated = validate_username(username)
        return await self._users.set_ban(
            validated,
            banned=False,
            reason="None",
            actor=actor,
        )

    async def disconnect_user(self, username: str) -> int:
        """Revoke every indexed session for a username, returning the count."""
        validated = validate_username(username)
        return await self._sessions.revoke_user_sessions(validated)

    async def list_pools(self) -> tuple[PoolSummary, ...]:
        """Return current pool state from PostgreSQL."""
        return await self._pools.list_pools()

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool = False,
    ) -> PoolAddResult:
        """Validate and register a pool with a generated per-pool secret."""
        request = build_pool_registration_request(
            identifier=identifier,
            name=name,
            host=host,
            port=port,
            hidden=hidden,
        )
        secret = generate_pool_secret()
        outcome = await self._pools.add_pool(
            identifier=request.identifier,
            name=request.name,
            host=request.host,
            port=request.port,
            hidden=request.hidden,
            secret_hash=hash_pool_secret(secret),
        )
        return PoolAddResult(
            outcome=outcome,
            secret=secret if outcome is PoolRegistrationOutcome.CREATED else None,
        )

    async def remove_pool(self, identifier: str) -> bool:
        """Validate and delete a pool from the live pool list."""
        validated = validate_pool_identifier(identifier)
        return await self._pools.remove_pool(validated)

    async def verify_account(self, username: str, *, actor: str = "admin-tui") -> bool:
        """Mark a user's rig as verified in PostgreSQL."""
        validated = validate_username(username)
        return await self._users.set_rig_verified(
            validated,
            verified=True,
            actor=actor,
        )

    async def unverify_account(self, username: str, *, actor: str = "admin-tui") -> bool:
        """Clear a user's rig verification in PostgreSQL."""
        validated = validate_username(username)
        return await self._users.set_rig_verified(
            validated,
            verified=False,
            actor=actor,
        )

    def add_jailed(self, username: str) -> bool:
        return self._moderation.add_jailed(username)

    def remove_jailed(self, username: str) -> bool:
        return self._moderation.remove_jailed(username)

    def add_whitelisted_ip(self, ip: str) -> bool:
        return self._moderation.add_whitelisted_ip(ip)

    def remove_whitelisted_ip(self, ip: str) -> bool:
        return self._moderation.remove_whitelisted_ip(ip)

    def add_whitelisted_username(self, username: str) -> bool:
        return self._moderation.add_whitelisted_username(username)

    def remove_whitelisted_username(self, username: str) -> bool:
        return self._moderation.remove_whitelisted_username(username)


def format_amount(value: Decimal) -> str:
    """Format a NUMERIC balance without scientific notation or trailing zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def format_hashrate(value: float) -> str:
    """Format a hashrate with a compact SI-style suffix."""
    if value <= 0:
        return "0 H/s"
    units = ("H/s", "kH/s", "MH/s", "GH/s", "TH/s", "PH/s")
    index = 0
    scaled = float(value)
    while scaled >= 1000 and index < len(units) - 1:
        scaled /= 1000
        index += 1
    precision = 2 if scaled < 10 else 1 if scaled < 100 else 0
    return f"{scaled:.{precision}f} {units[index]}"


def _read_system_usage() -> tuple[float, float]:
    cpu = round(float(psutil.cpu_percent(interval=0.05)), 1)
    ram = round(float(psutil.virtual_memory().percent), 1)
    return cpu, ram
