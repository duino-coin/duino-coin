"""Tests for JSON logging, correlation ids and Prometheus metrics."""

from __future__ import annotations

import json
import logging

from duco_server.gateway.health import HealthServer
from duco_server.infra.logging_config import (
    JsonFormatter,
    configure_logging,
    get_correlation_id,
    new_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from duco_server.infra.metrics import Metrics


def test_json_formatter_includes_required_fields_and_extra() -> None:
    formatter = JsonFormatter()
    token = set_correlation_id("corr-123")
    try:
        record = logging.LogRecord(
            name="duco_server.test",
            level=logging.WARNING,
            pathname=__file__,
            lineno=10,
            msg="hello %s",
            args=("world",),
            exc_info=None,
        )
        record.command = "LOGI"
        payload = json.loads(formatter.format(record))
    finally:
        reset_correlation_id(token)

    assert payload["level"] == "WARNING"
    assert payload["component"] == "duco_server.test"
    assert payload["message"] == "hello world"
    assert payload["correlation_id"] == "corr-123"
    assert payload["command"] == "LOGI"
    assert payload["timestamp"].endswith("+00:00")


def test_json_formatter_serializes_exceptions() -> None:
    formatter = JsonFormatter()
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        exc_info = sys.exc_info()
        record = logging.LogRecord(
            name="duco_server.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=10,
            msg="failed",
            args=(),
            exc_info=exc_info,
        )
    payload = json.loads(formatter.format(record))
    assert "ValueError: boom" in payload["exception"]


def test_correlation_id_context_helpers() -> None:
    assert get_correlation_id() is None
    first = new_correlation_id()
    second = new_correlation_id()
    assert first != second
    token = set_correlation_id(first)
    assert get_correlation_id() == first
    nested = set_correlation_id(second)
    assert get_correlation_id() == second
    reset_correlation_id(nested)
    assert get_correlation_id() == first
    reset_correlation_id(token)
    assert get_correlation_id() is None


def test_configure_logging_installs_json_handler(caplog: object) -> None:
    del caplog
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    try:
        configure_logging("DEBUG")
        assert root.level == logging.DEBUG
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
    finally:
        root.handlers.clear()
        root.handlers.extend(old_handlers)
        root.setLevel(old_level)


def test_metrics_methods_and_prometheus_render() -> None:
    metrics = Metrics()
    metrics.connection_opened()
    metrics.observe_command("LOGI", outcome="ok", duration_seconds=0.02)
    metrics.observe_command("BALA", outcome="error", duration_seconds=0.1)
    metrics.record_share("accepted")
    metrics.record_error("gateway", "timeout")
    metrics.record_pool_sync("pool-1", timestamp=1234.5)
    metrics.set_ready(True)
    metrics.connection_closed()

    body, content_type = metrics.render()
    text = body.decode("utf-8")
    assert "text/plain" in content_type or "openmetrics" in content_type
    for metric_name in (
        "duco_active_connections",
        "duco_connections_total",
        "duco_commands_total",
        "duco_command_duration_seconds",
        "duco_shares_total",
        "duco_errors_total",
        "duco_pool_last_sync_timestamp_seconds",
        "duco_ready",
    ):
        assert metric_name in text
    assert 'duco_commands_total{command="LOGI",outcome="ok"} 1.0' in text
    assert 'duco_pool_last_sync_timestamp_seconds{pool="pool-1"} 1234.5' in text
    assert "duco_ready 1.0" in text


async def test_health_server_exposes_prometheus_metrics() -> None:
    import asyncio

    async def ready() -> bool:
        return True

    metrics = Metrics()
    metrics.set_ready(True)
    from pydantic import SecretStr

    server = HealthServer(
        port=0,
        ready_check=ready,
        metrics=metrics,
        metrics_token=SecretStr("metrics-token"),
    )
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(b"GET /metrics HTTP/1.1\r\nAuthorization: Bearer metrics-token\r\n\r\n")
            await writer.drain()
            response = (await asyncio.wait_for(reader.read(), timeout=2.0)).decode("latin-1")
        finally:
            writer.close()
            await writer.wait_closed()
        assert response.startswith("HTTP/1.1 200 OK\r\n")
        assert "duco_ready 1.0" in response
    finally:
        await server.close()
