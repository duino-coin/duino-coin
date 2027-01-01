"""Miner sessions repository: TTL heartbeats, cleanup and export snapshots."""

from dataclasses import dataclass
from datetime import datetime
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Final
from uuid import uuid4

from duco_server.domain.mining import MinerHeartbeat
from duco_server.infra.db import Database

_SELECT_ACTIVE_QUERY: Final = (
    "SELECT threadid, username, hashrate, sharetime, accepted, rejected, diff, "
    "software, identifier, algorithm, pool, walletid, threads, kolkaid, ping, "
    "iot, sharerate "
    "FROM miner_sessions "
    "WHERE expires_at > $1 "
    "ORDER BY threadid"
)
_UPSERT_SESSION_QUERY: Final = (
    "INSERT INTO miner_sessions ("
    "session_id, threadid, username, hashrate, sharetime, accepted, rejected, "
    "diff, software, identifier, algorithm, pool, walletid, threads, kolkaid, "
    "ping, iot, sharerate, ip, last_seen, expires_at, pool_id"
    ") VALUES ("
    "$1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, "
    "$16, $17, $18, $19, $20, $21, $22"
    ") ON CONFLICT (threadid) DO UPDATE SET "
    "username = EXCLUDED.username, hashrate = EXCLUDED.hashrate, "
    "sharetime = EXCLUDED.sharetime, accepted = EXCLUDED.accepted, "
    "rejected = EXCLUDED.rejected, diff = EXCLUDED.diff, "
    "software = EXCLUDED.software, identifier = EXCLUDED.identifier, "
    "algorithm = EXCLUDED.algorithm, pool = EXCLUDED.pool, "
    "walletid = EXCLUDED.walletid, threads = EXCLUDED.threads, "
    "kolkaid = EXCLUDED.kolkaid, ping = EXCLUDED.ping, iot = EXCLUDED.iot, "
    "sharerate = EXCLUDED.sharerate, ip = EXCLUDED.ip, "
    "last_seen = EXCLUDED.last_seen, expires_at = EXCLUDED.expires_at "
    "WHERE miner_sessions.pool_id IS NOT DISTINCT FROM EXCLUDED.pool_id"
)
_COUNT_ACTIVE_FOR_POOL_QUERY: Final = (
    "SELECT COUNT(*) FROM miner_sessions WHERE pool_id = $1 AND expires_at > $2"
)
_DELETE_EXPIRED_QUERY: Final = (
    "DELETE FROM miner_sessions WHERE expires_at <= $1 RETURNING threadid"
)


@dataclass(frozen=True, slots=True)
class MinerSnapshot:
    """Legacy `minerapi.db :: Miners` row materialized by the exporter."""

    threadid: str
    username: str
    hashrate: float
    sharetime: float | None
    accepted: int
    rejected: int
    diff: int | None
    software: str | None
    identifier: str | None
    algorithm: str | None
    pool: str | None
    walletid: str | None
    threads: int | None
    kolkaid: int | None
    ping: int
    iot: str | None
    sharerate: int | None


class MinerSessionRepository:
    """Parameterized queries for active miner sessions."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_active(self, *, now: datetime) -> tuple[MinerSnapshot, ...]:
        """Return unexpired miner sessions in stable thread-id order."""
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        async with self._database.acquire() as connection:
            rows = await connection.fetch(_SELECT_ACTIVE_QUERY, now)
        return tuple(
            MinerSnapshot(
                threadid=str(row["threadid"]),
                username=str(row["username"]),
                hashrate=float(row["hashrate"]),
                sharetime=None if row["sharetime"] is None else float(row["sharetime"]),
                accepted=int(row["accepted"]),
                rejected=int(row["rejected"]),
                diff=None if row["diff"] is None else int(row["diff"]),
                software=None if row["software"] is None else str(row["software"]),
                identifier=None if row["identifier"] is None else str(row["identifier"]),
                algorithm=None if row["algorithm"] is None else str(row["algorithm"]),
                pool=None if row["pool"] is None else str(row["pool"]),
                walletid=None if row["walletid"] is None else str(row["walletid"]),
                threads=None if row["threads"] is None else int(row["threads"]),
                kolkaid=None if row["kolkaid"] is None else int(row["kolkaid"]),
                ping=int(row["ping"]),
                iot=None if row["iot"] is None else str(row["iot"]),
                sharerate=None if row["sharerate"] is None else int(row["sharerate"]),
            )
            for row in rows
        )

    async def upsert_session(
        self,
        heartbeat: MinerHeartbeat,
        *,
        last_seen: datetime,
        expires_at: datetime,
        pool_id: str | None = None,
    ) -> None:
        """Insert or refresh a miner session owned by the reporting pool."""
        _validate_timestamps(last_seen, expires_at)
        async with self._database.acquire() as connection:
            await connection.execute(
                _UPSERT_SESSION_QUERY,
                uuid4(),
                heartbeat.thread_id,
                heartbeat.username,
                heartbeat.hashrate,
                heartbeat.sharetime,
                heartbeat.accepted,
                heartbeat.rejected,
                heartbeat.diff,
                heartbeat.software,
                heartbeat.identifier,
                heartbeat.algorithm,
                heartbeat.pool,
                heartbeat.walletid,
                heartbeat.threads,
                heartbeat.kolkaid,
                heartbeat.ping,
                heartbeat.iot,
                heartbeat.sharerate,
                _parse_ip_address(heartbeat.ip),
                last_seen,
                expires_at,
                pool_id,
            )

    async def count_active_for_pool(self, pool_id: str, *, now: datetime) -> int:
        """Return active miner sessions belonging to a pool."""
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        async with self._database.acquire() as connection:
            value = await connection.fetchval(_COUNT_ACTIVE_FOR_POOL_QUERY, pool_id, now)
        return int(value or 0)

    async def delete_expired(self, *, now: datetime) -> tuple[str, ...]:
        """Delete sessions whose TTL elapsed and return their thread ids."""
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        async with self._database.acquire() as connection:
            rows = await connection.fetch(_DELETE_EXPIRED_QUERY, now)
        return tuple(str(row["threadid"]) for row in rows)


def _validate_timestamps(last_seen: datetime, expires_at: datetime) -> None:
    if last_seen.tzinfo is None or expires_at.tzinfo is None:
        raise ValueError("miner session timestamps must be timezone-aware")
    if expires_at <= last_seen:
        raise ValueError("expires_at must be after last_seen")


def _parse_ip_address(value: str | None) -> IPv4Address | IPv6Address | None:
    if value is None:
        return None
    return ip_address(value)
