"""Aggregated read queries for the live admin dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from duco_server.infra.db import Database


@dataclass(frozen=True, slots=True)
class TopUserMetric:
    """Account summary row shown in the dashboard leaderboard."""

    username: str
    balance: Decimal
    banned: bool


@dataclass(frozen=True, slots=True)
class MinerConnectionRow:
    """Active miner session row for the live connections table."""

    threadid: str
    username: str
    ip: str | None
    pool: str | None
    hashrate: float
    accepted: int
    rejected: int


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """Recent administrative audit-log entry."""

    ts: datetime
    actor: str | None
    action: str
    target: str | None
    details: str | None


@dataclass(frozen=True, slots=True)
class DashboardDBStats:
    """Database snapshot backing the live dashboard cards and charts."""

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
    last_block_hash: str = "Unknown"
    history_users: tuple[int, ...] = ()
    history_miners: tuple[int, ...] = ()
    history_blocks: tuple[int, ...] = ()
    top_users: tuple[TopUserMetric, ...] = ()
    recent_audit: tuple[AuditEntry, ...] = ()


class AdminMetricsRepository:
    """Read-only aggregates used by the admin dashboard."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def snapshot(self) -> DashboardDBStats:
        """Return one consistent-enough dashboard aggregate snapshot."""
        async with self._database.acquire() as connection:
            users = await connection.fetchrow(
                "SELECT COUNT(*) AS total, "
                "COUNT(*) FILTER (WHERE ban <> 0) AS banned, "
                "COUNT(*) FILTER (WHERE rig_verified) AS verified, "
                "COALESCE(SUM(balance), 0) AS total_balance "
                "FROM users"
            )
            miners = await connection.fetchrow(
                "SELECT COUNT(*) AS active, "
                "COALESCE(SUM(hashrate), 0) AS hashrate "
                "FROM miner_sessions WHERE expires_at > now()"
            )
            chain = await connection.fetchrow(
                "SELECT blocks, last_block_hash FROM chain_state WHERE one_row"
            )
            found_blocks = await connection.fetchval("SELECT COUNT(*) FROM blocks")
            transactions = await connection.fetchrow(
                "SELECT COUNT(*) AS total, "
                "COUNT(*) FILTER (WHERE ts >= now() - interval '24 hours') AS recent "
                "FROM transactions"
            )
            pools = await connection.fetchrow(
                "SELECT COUNT(*) AS total, "
                "COUNT(*) FILTER (WHERE status = 'True' AND NOT disabled) AS online, "
                "COALESCE(SUM(connections), 0) AS connections "
                "FROM pools"
            )
            history_rows = await connection.fetch(
                "SELECT registered_users, active_miners FROM network_stats "
                "ORDER BY day_unix DESC LIMIT 60"
            )
            block_rows = await connection.fetch(
                "SELECT date_trunc('day', ts) AS day, COUNT(*) AS total "
                "FROM blocks WHERE ts >= now() - interval '30 days' "
                "GROUP BY 1 ORDER BY 1"
            )
            top_rows = await connection.fetch(
                "SELECT username, balance, ban FROM users ORDER BY balance DESC, username LIMIT 8"
            )
            audit_rows = await connection.fetch(
                "SELECT ts, actor, action, target, details FROM audit_log ORDER BY id DESC LIMIT 12"
            )

        return DashboardDBStats(
            registered_users=int(users["total"]) if users else 0,
            banned_users=int(users["banned"]) if users else 0,
            verified_users=int(users["verified"]) if users else 0,
            total_balance=Decimal(str(users["total_balance"])) if users else Decimal("0"),
            active_miners=int(miners["active"]) if miners else 0,
            total_hashrate=float(miners["hashrate"]) if miners else 0.0,
            blocks=int(chain["blocks"]) if chain else 0,
            found_blocks=int(found_blocks or 0),
            transactions_total=int(transactions["total"]) if transactions else 0,
            transactions_24h=int(transactions["recent"]) if transactions else 0,
            pools_total=int(pools["total"]) if pools else 0,
            pools_online=int(pools["online"]) if pools else 0,
            pool_connections=int(pools["connections"]) if pools else 0,
            last_block_hash=str(chain["last_block_hash"]) if chain else "Unknown",
            history_users=tuple(int(row["registered_users"]) for row in reversed(history_rows)),
            history_miners=tuple(int(row["active_miners"]) for row in reversed(history_rows)),
            history_blocks=tuple(int(row["total"]) for row in block_rows),
            top_users=tuple(
                TopUserMetric(
                    username=str(row["username"]),
                    balance=Decimal(str(row["balance"])),
                    banned=int(row["ban"]) != 0,
                )
                for row in top_rows
            ),
            recent_audit=tuple(
                AuditEntry(
                    ts=row["ts"],
                    actor=None if row["actor"] is None else str(row["actor"]),
                    action=str(row["action"]),
                    target=None if row["target"] is None else str(row["target"]),
                    details=None if row["details"] is None else str(row["details"]),
                )
                for row in audit_rows
            ),
        )

    async def list_miner_connections(self) -> tuple[MinerConnectionRow, ...]:
        """Return unexpired miner sessions with IP and pool for the TUI table."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT threadid, username, ip::text AS ip, pool, hashrate, "
                "accepted, rejected FROM miner_sessions "
                "WHERE expires_at > now() ORDER BY last_seen DESC, threadid"
            )
        return tuple(
            MinerConnectionRow(
                threadid=str(row["threadid"]),
                username=str(row["username"]),
                ip=None if row["ip"] is None else str(row["ip"]),
                pool=None if row["pool"] is None else str(row["pool"]),
                hashrate=float(row["hashrate"]),
                accepted=int(row["accepted"]),
                rejected=int(row["rejected"]),
            )
            for row in rows
        )
