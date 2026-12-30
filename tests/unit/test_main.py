"""Tests for the gateway application wiring and entrypoint."""

import asyncio
from typing import Any

import pytest

from duco_server import main as main_module
from duco_server.config import Settings
from duco_server.infra.db import Database
from duco_server.main import GatewayApplication, run_gateway


class FakeDatabase:
    """Fake Database wrapper tracking close calls."""

    def __init__(self) -> None:
        self.closed = False
        self.close_calls = 0

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class FakeRedis:
    """Fake Redis client tracking close calls."""

    def __init__(self) -> None:
        self.closed = False
        self.close_calls = 0

    async def aclose(self) -> None:
        self.closed = True
        self.close_calls += 1


class FakeListener:
    """Fake asyncio.Server listener."""

    def __init__(self) -> None:
        self.closed = False
        self.wait_closed_calls = 0

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.wait_closed_calls += 1


def _settings(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ports: str = "2806-2807",
    server_ver: str = "2.0.0",
    health_port: int | None = None,
) -> Settings:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    return Settings(
        _env_file=None,
        ports=ports,
        server_ver=server_ver,
        health_port=health_port,
    )


@pytest.fixture
def fake_infra(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FakeDatabase, FakeRedis, list[FakeListener]]:
    database = FakeDatabase()
    redis = FakeRedis()
    listeners: list[FakeListener] = []

    async def fake_connect(dsn: str) -> FakeDatabase:
        del dsn
        return database

    def fake_redis_factory(url: str) -> FakeRedis:
        del url
        return redis

    async def fake_start_server(callback: Any, **kwargs: Any) -> FakeListener:
        del callback
        listener = FakeListener()
        listeners.append(listener)
        listener.port = kwargs["port"]  # type: ignore[attr-defined]
        return listener

    monkeypatch.setattr(Database, "connect", fake_connect)
    monkeypatch.setattr(main_module, "create_redis_client", fake_redis_factory)
    monkeypatch.setattr(asyncio, "start_server", fake_start_server)
    return database, redis, listeners


async def test_create_start_and_stop_gateway_application(
    monkeypatch: pytest.MonkeyPatch,
    fake_infra: tuple[FakeDatabase, FakeRedis, list[FakeListener]],
) -> None:
    database, redis, listeners = fake_infra
    settings = _settings(monkeypatch)

    application = await GatewayApplication.create(settings)
    assert len(application.servers) == 2
    assert database.closed is False
    assert redis.closed is False

    await application.start()
    assert [listener.port for listener in listeners] == [2806, 2807]  # type: ignore[attr-defined]
    assert not any(listener.closed for listener in listeners)

    await application.stop()
    assert all(listener.closed for listener in listeners)
    assert application.http_client.is_closed is True
    assert database.closed is True
    assert redis.closed is True


async def test_health_server_starts_and_closes_with_application(
    monkeypatch: pytest.MonkeyPatch,
    fake_infra: tuple[FakeDatabase, FakeRedis, list[FakeListener]],
) -> None:
    started: list[int] = []
    closed: list[bool] = []

    async def fake_start(self: Any) -> None:
        started.append(self.port)

    async def fake_close(self: Any) -> None:
        del self
        closed.append(True)

    monkeypatch.setattr(main_module.HealthServer, "start", fake_start)
    monkeypatch.setattr(main_module.HealthServer, "close", fake_close)
    settings = _settings(monkeypatch, health_port=9000)
    application = await GatewayApplication.create(settings)

    assert application.health_server is not None
    await application.start()
    assert started == [9000]
    await application.stop()
    assert closed == [True]
    assert application.http_client.is_closed is True


async def test_create_closes_database_if_redis_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()

    async def fake_connect(dsn: str) -> FakeDatabase:
        del dsn
        return database

    def failing_redis(url: str) -> Any:
        del url
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(Database, "connect", fake_connect)
    monkeypatch.setattr(main_module, "create_redis_client", failing_redis)

    with pytest.raises(RuntimeError, match="redis unavailable"):
        await GatewayApplication.create(_settings(monkeypatch))
    assert database.closed is True


async def test_create_closes_infra_if_handler_build_fails(
    monkeypatch: pytest.MonkeyPatch,
    fake_infra: tuple[FakeDatabase, FakeRedis, list[FakeListener]],
) -> None:
    database, redis, _ = fake_infra

    with pytest.raises(ValueError, match="server version"):
        await GatewayApplication.create(_settings(monkeypatch, server_ver="bad\nversion"))
    assert database.closed is True
    assert redis.closed is True


async def test_start_rolls_back_already_started_listeners(
    monkeypatch: pytest.MonkeyPatch,
    fake_infra: tuple[FakeDatabase, FakeRedis, list[FakeListener]],
) -> None:
    database, redis, listeners = fake_infra
    settings = _settings(monkeypatch)
    application = await GatewayApplication.create(settings)

    calls = 0

    async def flaky_start_server(callback: Any, **kwargs: Any) -> FakeListener:
        nonlocal calls
        del callback, kwargs
        calls += 1
        if calls == 1:
            listener = FakeListener()
            listeners.append(listener)
            return listener
        raise OSError("port in use")

    monkeypatch.setattr(asyncio, "start_server", flaky_start_server)

    with pytest.raises(OSError, match="port in use"):
        await application.start()
    assert len(listeners) == 1
    assert listeners[0].closed is True
    await application.stop()
    assert database.closed is True
    assert redis.closed is True


async def test_serve_starts_waits_and_stops(
    monkeypatch: pytest.MonkeyPatch,
    fake_infra: tuple[FakeDatabase, FakeRedis, list[FakeListener]],
) -> None:
    database, redis, listeners = fake_infra
    settings = _settings(monkeypatch)
    application = await GatewayApplication.create(settings)
    waited = False

    async def fake_wait() -> None:
        nonlocal waited
        waited = True

    monkeypatch.setattr(main_module, "_wait_for_shutdown", fake_wait)

    await application.serve()

    assert waited is True
    assert len(listeners) == 2
    assert all(listener.closed for listener in listeners)
    assert database.closed is True
    assert redis.closed is True


async def test_wait_for_shutdown_is_cancellable() -> None:
    task = asyncio.create_task(main_module._wait_for_shutdown())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_run_gateway_creates_and_serves_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = False
    received_settings: list[Settings] = []

    class FakeApplication:
        async def serve(self) -> None:
            nonlocal served
            served = True

    async def fake_create(settings: Settings) -> FakeApplication:
        received_settings.append(settings)
        return FakeApplication()

    monkeypatch.setattr(GatewayApplication, "create", fake_create)
    settings = _settings(monkeypatch)

    await run_gateway(settings)

    assert served is True
    assert received_settings == [settings]


def test_main_configures_logging_and_runs_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(monkeypatch)
    ran: list[object] = []

    def fake_asyncio_run(coroutine: Any) -> None:
        ran.append(coroutine)
        coroutine.close()

    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module.asyncio, "run", fake_asyncio_run)

    main_module.main()

    assert len(ran) == 1
