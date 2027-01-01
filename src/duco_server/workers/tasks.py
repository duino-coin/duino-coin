"""arq worker entrypoints for periodic and queued background jobs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypedDict, cast

import httpx
from arq import cron
from arq.connections import RedisSettings
from arq.typing import WorkerSettingsType
from redis.asyncio import Redis as AsyncRedis

from duco_server.config import (
    AdminSettings,
    get_admin_settings,
    get_backup_settings,
)
from duco_server.gateway.ratelimit import RateLimiter
from duco_server.infra.db import Database
from duco_server.infra.logging_config import configure_logging
from duco_server.infra.mailer import Mailer
from duco_server.infra.redis import create_redis_client
from duco_server.infra.repos.alts import AltsRepository
from duco_server.infra.repos.blocks import BlocksRepository
from duco_server.infra.repos.legacy_read_models import LegacyReadModelRepository
from duco_server.infra.repos.miner_sessions import MinerSessionRepository
from duco_server.infra.repos.pools import PoolsRepository
from duco_server.infra.repos.prices import PriceRepository
from duco_server.infra.repos.transactions import TransactionRepository
from duco_server.infra.repos.users import UserRepository
from duco_server.infra.runtime import run_async
from duco_server.workers.alts import (
    AltAccountChecker,
    AltCheckResult,
    ChainAccountResult,
)
from duco_server.workers.backups import (
    BackupOutcome,
    BackupTool,
    BackupWorker,
    RestoreCheckOutcome,
    SubprocessBackupRunner,
)
from duco_server.workers.exporter import ExporterWorker, ExportResult
from duco_server.workers.miner_registry import MinerRegistryWorker
from duco_server.workers.prices import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DucoPriceFetcher,
    PriceWorker,
)
from duco_server.workers.promo import PromoQueue, PromoRunResult, PromoWorker

logger = logging.getLogger(__name__)

DEFAULT_ARQ_QUEUE_NAME: Final = "arq:queue"
ARQ_JOB_TIMEOUT_SECONDS: Final = 7200
ARQ_MAX_JOBS: Final = 5
ARQ_MAX_TRIES: Final = 3
BACKUP_JOB_TIMEOUT_SECONDS: Final = 7200

_EVERY_FIVE_MINUTES: Final = set(range(0, 60, 5))
_EVERY_TEN_SECONDS: Final = set(range(0, 60, 10))
_EVERY_THIRTY_SECONDS: Final = {0, 30}


class WorkerContext(TypedDict):
    """Shared resources created on arq worker startup."""

    database: Database
    redis: AsyncRedis
    http_client: httpx.AsyncClient
    settings: AdminSettings
    started_at: datetime


def _create_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(DEFAULT_HTTP_TIMEOUT_SECONDS))


def _as_context(ctx: dict[Any, Any]) -> WorkerContext:
    return cast(WorkerContext, ctx)


def _url_secret(url: str) -> str:
    from urllib.parse import unquote, urlsplit

    password = urlsplit(url).password
    return "" if password is None else unquote(password)


async def startup(ctx: dict[str, Any]) -> None:
    """Open shared PostgreSQL/Redis/HTTP clients for the arq worker process."""
    settings = get_admin_settings()
    configure_logging(
        settings.log_level,
        log_file=settings.log_file,
        redis_url=settings.redis_url,
    )
    database = await Database.connect(settings.database_url)
    try:
        redis = create_redis_client(settings.redis_url)
    except Exception:
        await database.close()
        raise
    try:
        http_client = _create_http_client()
    except Exception:
        await redis.aclose()
        await database.close()
        raise
    ctx["database"] = database
    ctx["redis"] = redis
    ctx["http_client"] = http_client
    ctx["settings"] = settings
    ctx["started_at"] = datetime.now(UTC)


async def shutdown(ctx: dict[str, Any]) -> None:
    """Close shared clients created by startup."""
    http_client = ctx.get("http_client")
    if http_client is not None:
        await http_client.aclose()
    redis = ctx.get("redis")
    if redis is not None:
        await redis.aclose()
    database = ctx.get("database")
    if database is not None:
        await database.close()


async def run_prices_task(ctx: dict[Any, Any]) -> bool:
    """Fetch current DUCO prices and upsert them into price_history."""
    context = _as_context(ctx)
    settings = context["settings"]
    tronscan_key = (
        settings.tronscan_api_key.get_secret_value()
        if settings.tronscan_api_key is not None
        else None
    )
    fetcher = DucoPriceFetcher(
        context["http_client"],
        tronscan_api_key=tronscan_key or None,
    )
    worker = PriceWorker(
        repository=PriceRepository(context["database"]),
        fetcher=fetcher,
    )
    return await worker.run_once()


async def run_miner_registry_task(ctx: dict[Any, Any]) -> int:
    """Expire stale miner sessions in PostgreSQL and Redis."""
    context = _as_context(ctx)
    worker = MinerRegistryWorker(
        repository=MinerSessionRepository(context["database"]),
        redis=context["redis"],
    )
    return await worker.run_once()


EXPORTER_LOCK_KEY: Final = "duco:exporter:lock"
EXPORTER_LOCK_TTL_SECONDS: Final = 600
EXPORTER_LOCK_RENEW_SECONDS: Final = 120.0
_EXPORTER_LOCK_RENEW_SCRIPT: Final = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], tonumber(ARGV[2]))
end
return 0
"""


async def _renew_exporter_lock(redis: Any, token: str) -> None:
    while True:
        await asyncio.sleep(EXPORTER_LOCK_RENEW_SECONDS)
        try:
            eval_fn = getattr(redis, "eval", None)
            if callable(eval_fn):
                renewed = await eval_fn(
                    _EXPORTER_LOCK_RENEW_SCRIPT,
                    1,
                    EXPORTER_LOCK_KEY,
                    token,
                    str(EXPORTER_LOCK_TTL_SECONDS),
                )
                if not renewed:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("failed to renew exporter lock", exc_info=True)
            return


async def run_exporter_task(ctx: dict[Any, Any]) -> ExportResult | None:
    """Materialize SQLite/JSON REST read-models, allowing only one run at a time."""
    context = _as_context(ctx)
    settings = context["settings"]
    database = context["database"]
    redis = context["redis"]
    lock_token = datetime.now(UTC).isoformat()
    acquired = True
    if hasattr(redis, "set"):
        acquired = bool(
            await redis.set(
                EXPORTER_LOCK_KEY,
                lock_token,
                nx=True,
                ex=EXPORTER_LOCK_TTL_SECONDS,
            )
        )
        if not acquired:
            logger.info("exporter run skipped: another export is still running")
            return None
    renew_task = (
        asyncio.create_task(_renew_exporter_lock(redis, lock_token))
        if acquired and hasattr(redis, "eval")
        else None
    )
    worker = ExporterWorker(
        miners=MinerSessionRepository(database),
        transactions=TransactionRepository(database),
        pools=PoolsRepository(database),
        blocks=BlocksRepository(database),
        users=UserRepository(database),
        prices=PriceRepository(database),
        alts=AltsRepository(database),
        legacy=LegacyReadModelRepository(database),
        output_dir=Path(settings.exporter_output_dir),
        public_dir=Path(settings.exporter_public_dir),
        jailed_file=Path(settings.exporter_jailed_file),
        notices_source_dir=(
            Path(settings.exporter_notices_dir) if settings.exporter_notices_dir else None
        ),
        pool_rewards_file=Path(settings.pool_rewards_file),
        server_version=settings.server_ver,
        legacy_compat=settings.exporter_legacy_compat,
        pseudonym_key=_url_secret(settings.database_url),
    )
    try:
        return await worker.run_once()
    finally:
        if renew_task is not None:
            renew_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renew_task
        if acquired and hasattr(redis, "delete"):
            try:
                current = await redis.get(EXPORTER_LOCK_KEY)
                if current == lock_token:
                    await redis.delete(EXPORTER_LOCK_KEY)
            except Exception:
                logger.warning("failed to release exporter lock", exc_info=True)


async def run_promo_task(ctx: dict[Any, Any]) -> PromoRunResult:
    """Drain the rate-limited promotional email queue."""
    context = _as_context(ctx)
    worker = PromoWorker(
        queue=PromoQueue(context["redis"]),
        mailer=Mailer.from_environment(),
        rate_limiter=RateLimiter(context["redis"]),
    )
    return await worker.run_once()


async def run_backup_task(ctx: dict[Any, Any]) -> BackupOutcome | None:
    """Run the scheduled database backup and fail loudly on errors."""
    del ctx
    settings = get_backup_settings()
    admin_settings = get_admin_settings()
    worker = BackupWorker(
        tool=BackupTool(settings.backup_tool),
        runner=SubprocessBackupRunner(),
        stanza=settings.backup_stanza,
        pgdata=settings.backup_pgdata,
        binary=settings.backup_binary,
        database_url=admin_settings.database_url,
        backup_dir=Path(settings.backup_dir),
        retention_days=settings.backup_retention_days,
    )
    outcome = await worker.run_once()
    if outcome is None or not getattr(outcome, "succeeded", True):
        raise RuntimeError("scheduled database backup failed; inspect worker logs")
    return outcome


async def run_backup_restore_check_task(
    ctx: dict[Any, Any],
) -> RestoreCheckOutcome | None:
    """Restore the latest backup to a scratch dir and verify PG_VERSION."""
    del ctx
    settings = get_backup_settings()
    admin_settings = get_admin_settings()
    worker = BackupWorker(
        tool=BackupTool(settings.backup_tool),
        runner=SubprocessBackupRunner(),
        stanza=settings.backup_stanza,
        pgdata=settings.backup_pgdata,
        binary=settings.backup_binary,
        database_url=admin_settings.database_url,
        backup_dir=Path(settings.backup_dir),
        retention_days=settings.backup_retention_days,
    )
    outcome = await worker.verify_restore()
    if outcome is None or not getattr(outcome, "succeeded", True):
        raise RuntimeError("scheduled backup restore verification failed")
    return outcome


async def run_alt_ip_check_task(
    ctx: dict[Any, Any],
    ip: str,
    username: str,
) -> AltCheckResult:
    """Run one queued alt-account check for an IP/username pair."""
    context = _as_context(ctx)
    checker = AltAccountChecker(AltsRepository(context["database"]))
    return await checker.check_ip(ip, username)


async def run_alt_chain_check_task(
    ctx: dict[Any, Any],
    address: str,
    username: str,
) -> ChainAccountResult:
    """Run one queued chain-address ownership check."""
    context = _as_context(ctx)
    checker = AltAccountChecker(AltsRepository(context["database"]))
    return await checker.check_chain_account(address, username)


_CRON_JOBS = (
    cron(
        run_prices_task,
        minute=_EVERY_FIVE_MINUTES,
        second=0,
        max_tries=2,
    ),
    cron(
        run_miner_registry_task,
        second=0,
        max_tries=2,
    ),
    cron(
        run_exporter_task,
        second=_EVERY_TEN_SECONDS,
        max_tries=1,
    ),
    cron(
        run_promo_task,
        second=_EVERY_THIRTY_SECONDS,
        max_tries=1,
    ),
    cron(
        run_backup_task,
        hour=3,
        minute=0,
        second=0,
        timeout=BACKUP_JOB_TIMEOUT_SECONDS,
        max_tries=1,
    ),
    cron(
        run_backup_restore_check_task,
        weekday="sun",
        hour=5,
        minute=0,
        second=0,
        timeout=BACKUP_JOB_TIMEOUT_SECONDS,
        max_tries=1,
    ),
)


def _redis_settings_from_env() -> RedisSettings:
    return RedisSettings.from_dsn(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))


class WorkerSettings:
    """arq CLI settings: `arq duco_server.workers.tasks.WorkerSettings`."""

    functions = (
        run_prices_task,
        run_miner_registry_task,
        run_exporter_task,
        run_promo_task,
        run_backup_task,
        run_backup_restore_check_task,
        run_alt_ip_check_task,
        run_alt_chain_check_task,
    )
    cron_jobs = _CRON_JOBS
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _redis_settings_from_env()
    queue_name = DEFAULT_ARQ_QUEUE_NAME
    job_timeout = ARQ_JOB_TIMEOUT_SECONDS
    max_jobs = ARQ_MAX_JOBS
    max_tries = ARQ_MAX_TRIES
    timezone = UTC


def main() -> None:
    """Run the arq worker programmatically as a module."""
    from arq.worker import create_worker

    configure_logging(
        logging.INFO,
        log_file=os.environ.get("LOG_FILE"),
        redis_url=os.environ.get("REDIS_URL"),
    )
    worker = create_worker(cast(WorkerSettingsType, WorkerSettings))
    run_async(worker.async_run())


if __name__ == "__main__":
    main()
