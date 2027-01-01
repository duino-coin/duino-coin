"""Active miner registry: TTL heartbeats in Redis/PostgreSQL and zombie expiry."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from redis.asyncio import Redis as AsyncRedis

from duco_server.config import get_admin_settings
from duco_server.domain.mining import MinerHeartbeat
from duco_server.infra.db import Database
from duco_server.infra.redis import create_redis_client, miner_key
from duco_server.infra.repos.miner_sessions import MinerSessionRepository

logger = logging.getLogger(__name__)

DEFAULT_MINER_TTL_SECONDS: Final = 120
DEFAULT_SWEEP_INTERVAL_SECONDS: Final = 60.0
MAX_MINER_SESSIONS_PER_POOL: Final = 50_000


@dataclass(frozen=True, slots=True)
class MinerRegistryWorker:
    """Record miner heartbeats and periodically expire zombie sessions."""

    repository: MinerSessionRepository
    redis: AsyncRedis
    ttl_seconds: int = DEFAULT_MINER_TTL_SECONDS
    interval_seconds: float = DEFAULT_SWEEP_INTERVAL_SECONDS
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        if isinstance(self.ttl_seconds, bool) or self.ttl_seconds <= 0:
            raise ValueError("miner TTL must be positive")
        if self.interval_seconds <= 0:
            raise ValueError("miner sweep interval must be positive")

    async def check_pool_capacity(self, pool_id: str, incoming: int) -> None:
        """Reject a settlement batch that would exceed the pool's active miner quota."""
        now = self.clock()
        existing = await self.repository.count_active_for_pool(pool_id, now=now)
        if existing + incoming > MAX_MINER_SESSIONS_PER_POOL:
            raise RuntimeError("pool active miner session quota exceeded")

    async def touch(
        self,
        heartbeat: MinerHeartbeat,
        *,
        ttl_seconds: int | None = None,
        pool_id: str | None = None,
    ) -> datetime:
        """Persist a miner heartbeat and cache it in Redis with a TTL."""
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if isinstance(ttl, bool) or ttl <= 0:
            raise ValueError("miner TTL must be positive")
        now = self.clock()
        expires_at = now + timedelta(seconds=ttl)
        await self.repository.upsert_session(
            heartbeat,
            last_seen=now,
            expires_at=expires_at,
            pool_id=pool_id,
        )
        payload = _cache_payload(heartbeat, last_seen=now, expires_at=expires_at)
        try:
            await self.redis.set(
                miner_key(heartbeat.thread_id),
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                ex=ttl,
            )
        except Exception:
            logger.exception("failed to cache miner %s in Redis", heartbeat.thread_id)
        return expires_at

    async def run_once(self) -> int:
        """Delete expired miner sessions and their Redis cache entries."""
        expired = await self.repository.delete_expired(now=self.clock())
        if not expired:
            return 0
        try:
            await self.redis.delete(*(miner_key(thread_id) for thread_id in expired))
        except Exception:
            logger.exception("failed to delete expired miner entries from Redis")
        logger.info("expired %d miner sessions", len(expired))
        return len(expired)

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Sweep expired miners until the stop event is set."""
        stop = stop_event or asyncio.Event()
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("miner registry sweep failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                continue


def _cache_payload(
    heartbeat: MinerHeartbeat,
    *,
    last_seen: datetime,
    expires_at: datetime,
) -> dict[str, object]:
    return {
        "threadid": heartbeat.thread_id,
        "username": heartbeat.username,
        "hashrate": heartbeat.hashrate,
        "sharetime": heartbeat.sharetime,
        "accepted": heartbeat.accepted,
        "rejected": heartbeat.rejected,
        "diff": heartbeat.diff,
        "software": heartbeat.software,
        "identifier": heartbeat.identifier,
        "algorithm": heartbeat.algorithm,
        "pool": heartbeat.pool,
        "walletid": heartbeat.walletid,
        "threads": heartbeat.threads,
        "kolkaid": heartbeat.kolkaid,
        "ping": heartbeat.ping,
        "iot": heartbeat.iot,
        "sharerate": heartbeat.sharerate,
        "ip": heartbeat.ip,
        "last_seen": last_seen.isoformat(),
        "expires_at": expires_at.isoformat(),
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the miner registry argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.miner_registry",
        description="Expire stale active-miner sessions in PostgreSQL and Redis.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run a single expiry sweep and exit",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_SWEEP_INTERVAL_SECONDS,
        help="seconds between expiry sweeps in continuous mode",
    )
    return parser


async def run_miner_registry_worker(args: argparse.Namespace) -> int:
    """Connect to PostgreSQL/Redis and run one sweep or the continuous loop."""
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        redis = create_redis_client(settings.redis_url)
        try:
            worker = MinerRegistryWorker(
                repository=MinerSessionRepository(database),
                redis=redis,
                interval_seconds=args.interval,
            )
            if args.once:
                await worker.run_once()
                return 0
            await worker.run_forever()
            return 0
        finally:
            await redis.aclose()
    finally:
        await database.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the miner registry worker."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(run_miner_registry_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
