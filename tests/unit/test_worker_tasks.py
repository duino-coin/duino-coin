"""Tests for the arq worker task wiring."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from duco_server.config import AdminSettings, BackupSettings
from duco_server.workers import tasks


@pytest.fixture(autouse=True)
def _admin_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = AdminSettings(
        _env_file=None,
        database_url="postgresql://duco:duco@localhost:5432/duco",
        redis_url="redis://localhost:6379/0",
    )
    monkeypatch.setattr(tasks, "get_admin_settings", lambda: settings)


class FakeDatabase:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeRedis:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class FakeHttpClient:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def _context() -> tasks.WorkerContext:
    settings = AdminSettings(
        _env_file=None,
        database_url="postgresql://duco:duco@localhost:5432/duco",
        redis_url="redis://localhost:6379/0",
    )
    return {
        "database": FakeDatabase(),  # type: ignore[typeddict-item]
        "redis": FakeRedis(),  # type: ignore[typeddict-item]
        "http_client": FakeHttpClient(),  # type: ignore[typeddict-item]
        "settings": settings,
        "started_at": tasks.datetime(2026, 12, 30, tzinfo=tasks.UTC),
    }


async def test_startup_and_shutdown_manage_shared_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()
    redis = FakeRedis()
    http_client = FakeHttpClient()

    async def fake_connect(dsn: str) -> FakeDatabase:
        del dsn
        return database

    def fake_redis(url: str) -> FakeRedis:
        del url
        return redis

    def fake_http() -> FakeHttpClient:
        return http_client

    monkeypatch.setattr(tasks.Database, "connect", fake_connect)
    monkeypatch.setattr(tasks, "create_redis_client", fake_redis)
    monkeypatch.setattr(tasks, "_create_http_client", fake_http)
    ctx: dict[str, Any] = {}

    await tasks.startup(ctx)

    assert ctx["database"] is database
    assert ctx["redis"] is redis
    assert ctx["http_client"] is http_client
    assert isinstance(ctx["settings"], AdminSettings)
    assert ctx["started_at"].tzinfo is tasks.UTC

    await tasks.shutdown(ctx)
    assert database.closed is True
    assert redis.closed is True
    assert http_client.closed is True


async def test_startup_closes_database_if_redis_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()

    async def fake_connect(dsn: str) -> FakeDatabase:
        del dsn
        return database

    def failing_redis(url: str) -> Any:
        del url
        raise RuntimeError("redis down")

    monkeypatch.setattr(tasks.Database, "connect", fake_connect)
    monkeypatch.setattr(tasks, "create_redis_client", failing_redis)

    with pytest.raises(RuntimeError, match="redis down"):
        await tasks.startup({})
    assert database.closed is True


async def test_startup_closes_clients_if_http_client_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()
    redis = FakeRedis()

    async def fake_connect(dsn: str) -> FakeDatabase:
        del dsn
        return database

    def fake_redis(url: str) -> FakeRedis:
        del url
        return redis

    def failing_http() -> Any:
        raise RuntimeError("http failed")

    monkeypatch.setattr(tasks.Database, "connect", fake_connect)
    monkeypatch.setattr(tasks, "create_redis_client", fake_redis)
    monkeypatch.setattr(tasks, "_create_http_client", failing_http)

    with pytest.raises(RuntimeError, match="http failed"):
        await tasks.startup({})
    assert database.closed is True
    assert redis.closed is True


async def test_task_functions_delegate_to_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    calls: list[tuple[str, Any]] = []

    class FakePricesWorker:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("prices_init", kwargs))

        async def run_once(self) -> bool:
            calls.append(("prices_run", None))
            return True

    class FakeRegistryWorker:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("registry_init", kwargs))

        async def run_once(self) -> int:
            return 7

    class FakeExporterWorker:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("exporter_init", kwargs))

        async def run_once(self) -> object:
            return "exported"

    class FakeMailer:
        @classmethod
        def from_environment(cls) -> FakeMailer:
            return cls()

    class FakePromoWorker:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("promo_init", kwargs))

        async def run_once(self) -> object:
            return "promo"

    class FakeBackupWorker:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("backup_init", kwargs))

        async def run_once(self) -> object:
            return "backup"

    class FakeBackupRestoreWorker:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("backup_init", kwargs))

        async def run_once(self) -> object:
            return "backup"

        async def verify_restore(self) -> object:
            calls.append(("backup_restore", None))
            return "restored"

    class FakeAltChecker:
        def __init__(self, repository: object) -> None:
            calls.append(("alt_init", repository))

        async def check_ip(self, ip: str, username: str) -> object:
            return ("ip", ip, username)

        async def check_chain_account(self, address: str, username: str) -> object:
            return ("chain", address, username)

    monkeypatch.setattr(tasks, "PriceWorker", FakePricesWorker)
    monkeypatch.setattr(tasks, "MinerRegistryWorker", FakeRegistryWorker)
    monkeypatch.setattr(tasks, "ExporterWorker", FakeExporterWorker)
    monkeypatch.setattr(tasks, "Mailer", FakeMailer)
    monkeypatch.setattr(tasks, "PromoWorker", FakePromoWorker)

    def fake_backup_worker(**kwargs: Any) -> object:
        calls.append(("backup_init", kwargs))
        return FakeBackupRestoreWorker(**kwargs)

    monkeypatch.setattr(tasks, "BackupWorker", fake_backup_worker)
    monkeypatch.setattr(tasks, "AltAccountChecker", FakeAltChecker)
    monkeypatch.setattr(
        tasks,
        "get_backup_settings",
        lambda: BackupSettings(_env_file=None),
    )

    assert await tasks.run_prices_task(ctx) is True
    assert await tasks.run_miner_registry_task(ctx) == 7
    assert await tasks.run_exporter_task(ctx) == "exported"
    assert await tasks.run_promo_task(ctx) == "promo"
    assert await tasks.run_backup_task(ctx) == "backup"
    assert await tasks.run_backup_restore_check_task(ctx) == "restored"
    assert await tasks.run_alt_ip_check_task(ctx, "192.0.2.10", "alice") == (
        "ip",
        "192.0.2.10",
        "alice",
    )
    assert await tasks.run_alt_chain_check_task(ctx, "addr-1", "alice") == (
        "chain",
        "addr-1",
        "alice",
    )

    kinds = [kind for kind, _ in calls]
    assert "prices_init" in kinds
    assert "registry_init" in kinds
    assert "exporter_init" in kinds
    assert "promo_init" in kinds
    assert "backup_init" in kinds
    assert "alt_init" in kinds
    exporter_kwargs = dict(calls)["exporter_init"]
    assert exporter_kwargs["output_dir"].as_posix() == "config"
    assert exporter_kwargs["public_dir"].as_posix() == "."
    assert exporter_kwargs["server_version"] == "4.0"


def test_worker_settings_registers_functions_and_cron_jobs() -> None:
    assert tasks.WorkerSettings.on_startup is tasks.startup
    assert tasks.WorkerSettings.on_shutdown is tasks.shutdown
    assert tasks.WorkerSettings.queue_name == "arq:queue"
    assert tasks.WorkerSettings.timezone is tasks.UTC
    function_names = {function.__name__ for function in tasks.WorkerSettings.functions}
    assert function_names == {
        "run_prices_task",
        "run_miner_registry_task",
        "run_exporter_task",
        "run_promo_task",
        "run_backup_task",
        "run_backup_restore_check_task",
        "run_alt_ip_check_task",
        "run_alt_chain_check_task",
    }
    cron_by_name = {job.coroutine.__name__: job for job in tasks.WorkerSettings.cron_jobs}
    assert set(cron_by_name) == {
        "run_prices_task",
        "run_miner_registry_task",
        "run_exporter_task",
        "run_promo_task",
        "run_backup_task",
        "run_backup_restore_check_task",
    }
    assert cron_by_name["run_prices_task"].minute == set(range(0, 60, 5))
    assert cron_by_name["run_exporter_task"].second == set(range(0, 60, 10))
    assert cron_by_name["run_promo_task"].second == {0, 30}
    backup = cron_by_name["run_backup_task"]
    assert (backup.hour, backup.minute, backup.second) == (3, 0, 0)
    assert backup.timeout_s == tasks.BACKUP_JOB_TIMEOUT_SECONDS


def test_worker_settings_builds_arq_worker() -> None:
    from arq.worker import create_worker

    async def check() -> None:
        worker = create_worker(tasks.WorkerSettings)
        assert len(worker.cron_jobs) == 6
        for name in (
            "run_prices_task",
            "run_miner_registry_task",
            "run_exporter_task",
            "run_promo_task",
            "run_backup_task",
            "run_backup_restore_check_task",
            "run_alt_ip_check_task",
            "run_alt_chain_check_task",
            "cron:run_prices_task",
            "cron:run_exporter_task",
        ):
            assert name in worker.functions

    asyncio.run(check())


def test_worker_settings_redis_settings_uses_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://redis.example:6380/2")
    settings = tasks._redis_settings_from_env()
    assert settings.host == "redis.example"
    assert settings.port == 6380
    assert settings.database == 2
    assert isinstance(tasks.WorkerSettings.redis_settings, type(settings))
