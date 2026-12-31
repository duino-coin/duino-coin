"""Prometheus metrics for gateway, workers and readiness."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

DEFAULT_DURATION_BUCKETS: Sequence[float] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


class Metrics:
    """Owns a Prometheus registry and the server's metric instruments."""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        self.active_connections = Gauge(
            "duco_active_connections",
            "Currently open protocol connections",
            registry=self.registry,
        )
        self.connections_total = Counter(
            "duco_connections_total",
            "Total accepted protocol connections",
            registry=self.registry,
        )
        self.commands_total = Counter(
            "duco_commands_total",
            "Protocol commands processed",
            ("command", "outcome"),
            registry=self.registry,
        )
        self.command_duration_seconds = Histogram(
            "duco_command_duration_seconds",
            "Protocol command handling latency in seconds",
            ("command",),
            buckets=DEFAULT_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.shares_total = Counter(
            "duco_shares_total",
            "Mining shares by outcome",
            ("outcome",),
            registry=self.registry,
        )
        self.errors_total = Counter(
            "duco_errors_total",
            "Errors by component and kind",
            ("component", "kind"),
            registry=self.registry,
        )
        self.pool_last_sync_timestamp = Gauge(
            "duco_pool_last_sync_timestamp_seconds",
            "Unix timestamp of the last successful PoolSync",
            ("pool",),
            registry=self.registry,
        )
        self.ready = Gauge(
            "duco_ready",
            "Readiness status (1 ready, 0 not ready)",
            registry=self.registry,
        )

    def connection_opened(self) -> None:
        """Record an accepted connection."""
        self.active_connections.inc()
        self.connections_total.inc()

    def connection_closed(self) -> None:
        """Record a closed connection."""
        self.active_connections.dec()

    def observe_command(self, command: str, *, outcome: str, duration_seconds: float) -> None:
        """Record one processed command and its latency."""
        self.commands_total.labels(command=command, outcome=outcome).inc()
        self.command_duration_seconds.labels(command=command).observe(max(0.0, duration_seconds))

    def record_share(self, outcome: str) -> None:
        """Record a share validation outcome."""
        self.shares_total.labels(outcome=outcome).inc()

    def record_error(self, component: str, kind: str) -> None:
        """Record an error counter increment."""
        self.errors_total.labels(component=component, kind=kind).inc()

    def record_pool_sync(self, pool_id: str, *, timestamp: float | None = None) -> None:
        """Record the timestamp of a successful pool sync."""
        value = timestamp if timestamp is not None else datetime.now(UTC).timestamp()
        self.pool_last_sync_timestamp.labels(pool=pool_id).set(value)

    def set_ready(self, ready: bool) -> None:
        """Set the readiness gauge."""
        self.ready.set(1.0 if ready else 0.0)

    def render(self) -> tuple[bytes, str]:
        """Render the current registry in Prometheus text exposition format."""
        return generate_latest(self.registry), CONTENT_TYPE_LATEST
