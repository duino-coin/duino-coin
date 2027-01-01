"""Tests for gateway health/readiness endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from duco_server.gateway.health import HealthServer, create_ready_check


async def _http(port: int, raw: bytes) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), timeout=2.0)
        return data.decode("latin-1")
    finally:
        writer.close()
        await writer.wait_closed()


async def _server(ready: list[bool]) -> HealthServer:
    async def ready_check() -> bool:
        return ready[0]

    server = HealthServer(host="127.0.0.1", port=0, ready_check=ready_check)
    await server.start()
    return server


async def test_healthz_returns_ok_even_when_not_ready() -> None:
    ready = [False]
    server = await _server(ready)
    try:
        response = await _http(server.port, b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        assert response.startswith("HTTP/1.1 200 OK\r\n")
        assert response.endswith("\r\n\r\nok\n")

        query_response = await _http(server.port, b"GET /healthz?x=1 HTTP/1.0\r\n\r\n")
        assert query_response.startswith("HTTP/1.1 200 OK\r\n")
    finally:
        await server.close()


async def test_readyz_reflects_readiness_check() -> None:
    ready = [False]
    server = await _server(ready)
    try:
        not_ready = await _http(server.port, b"GET /readyz HTTP/1.1\r\n\r\n")
        assert not_ready.startswith("HTTP/1.1 503 Service Unavailable\r\n")
        assert not_ready.endswith("\r\n\r\nnot ready\n")

        ready[0] = True
        ok = await _http(server.port, b"GET /readyz HTTP/1.1\r\n\r\n")
        assert ok.startswith("HTTP/1.1 200 OK\r\n")
        assert ok.endswith("\r\n\r\nok\n")
    finally:
        await server.close()


async def test_health_server_errors_and_methods() -> None:
    server = await _server([True])
    try:
        not_found = await _http(server.port, b"GET /nope HTTP/1.1\r\n\r\n")
        assert not_found.startswith("HTTP/1.1 404 Not Found\r\n")

        method = await _http(server.port, b"POST /healthz HTTP/1.1\r\n\r\n")
        assert method.startswith("HTTP/1.1 405 Method Not Allowed\r\n")
        assert "Allow: GET, HEAD\r\n" in method

        bad = await _http(server.port, b"BAD\r\n\r\n")
        assert bad.startswith("HTTP/1.1 400 Bad Request\r\n")

        head = await _http(server.port, b"HEAD /readyz HTTP/1.1\r\n\r\n")
        assert head.startswith("HTTP/1.1 200 OK\r\n")
        assert head.endswith("\r\n\r\n")
        assert "Content-Length: 3\r\n" in head
    finally:
        await server.close()


async def test_metrics_require_configured_bearer_token() -> None:
    from pydantic import SecretStr

    from duco_server.infra.metrics import Metrics

    async def ready() -> bool:
        return True

    metrics = Metrics()
    server = HealthServer(
        host="127.0.0.1",
        port=0,
        ready_check=ready,
        metrics=metrics,
        metrics_token=SecretStr("token-1"),
    )
    await server.start()
    try:
        hidden = await _http(server.port, b"GET /metrics HTTP/1.1\r\n\r\n")
        assert hidden.startswith("HTTP/1.1 401 Unauthorized\r\n")
        wrong = await _http(
            server.port,
            b"GET /metrics HTTP/1.1\r\nAuthorization: Bearer bad\r\n\r\n",
        )
        assert wrong.startswith("HTTP/1.1 401 Unauthorized\r\n")
        ok = await _http(
            server.port,
            b"GET /metrics HTTP/1.1\r\nAuthorization: Bearer token-1\r\n\r\n",
        )
        assert ok.startswith("HTTP/1.1 200 OK\r\n")
    finally:
        await server.close()

    no_token = HealthServer(host="127.0.0.1", port=0, ready_check=ready, metrics=metrics)
    await no_token.start()
    try:
        disabled = await _http(no_token.port, b"GET /metrics HTTP/1.1\r\n\r\n")
        assert disabled.startswith("HTTP/1.1 404 Not Found\r\n")
    finally:
        await no_token.close()


def test_health_rate_limiter_bounds_probe_bursts() -> None:
    from duco_server.gateway.health import _HealthRateLimiter

    limiter = _HealthRateLimiter(capacity=2, refill_per_second=1.0)
    assert limiter.allow("127.0.0.1", now=0.0) is True
    assert limiter.allow("127.0.0.1", now=0.0) is True
    assert limiter.allow("127.0.0.1", now=0.0) is False
    assert limiter.allow("127.0.0.1", now=1.0) is True
    assert limiter.allow("10.0.0.2", now=1.0) is True


async def test_health_server_handles_ready_check_exceptions() -> None:
    async def failing() -> bool:
        raise RuntimeError("db down")

    server = HealthServer(port=0, ready_check=failing)
    await server.start()
    try:
        response = await _http(server.port, b"GET /readyz HTTP/1.1\r\n\r\n")
        assert response.startswith("HTTP/1.1 503 Service Unavailable\r\n")
    finally:
        await server.close()


def test_health_server_validates_configuration() -> None:
    async def ready() -> bool:
        return True

    with pytest.raises(ValueError, match="host"):
        HealthServer(host="", ready_check=ready)
    with pytest.raises(ValueError, match="port"):
        HealthServer(port=70000, ready_check=ready)


class FakeConnection:
    def __init__(self, database: FakeHealthDatabase) -> None:
        self._database = database

    async def fetchval(self, query: str) -> Any:
        self._database.queries.append(query)
        if self._database.error is not None:
            raise self._database.error
        return self._database.value


class FakeHealthDatabase:
    def __init__(self, *, value: Any = 1, error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.queries: list[str] = []

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakeConnection]:
        yield FakeConnection(self)


class FakeHealthRedis:
    def __init__(self, *, pong: object = True, error: Exception | None = None) -> None:
        self.pong = pong
        self.error = error
        self.ping_calls = 0

    async def ping(self) -> object:
        self.ping_calls += 1
        if self.error is not None:
            raise self.error
        return self.pong


async def test_create_ready_check_requires_db_and_redis() -> None:
    database = FakeHealthDatabase()
    redis = FakeHealthRedis()
    check = create_ready_check(database, redis)  # type: ignore[arg-type]

    assert await check() is True
    assert database.queries == ["SELECT 1"]
    assert redis.ping_calls == 1

    redis.pong = False
    assert await check() is False

    redis.pong = True
    database.error = RuntimeError("db down")
    assert await check() is False

    database.error = None
    redis.error = RuntimeError("redis down")
    assert await check() is False

    database.value = 2
    redis.error = None
    assert await check() is False
