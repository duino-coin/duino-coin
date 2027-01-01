"""Minimal HTTP health endpoints (/healthz and /readyz) for the gateway process."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address
from typing import Final
from urllib.parse import parse_qs, urlsplit

from pydantic import SecretStr
from redis.asyncio import Redis as AsyncRedis

from duco_server.infra.db import Database
from duco_server.infra.metrics import Metrics

logger = logging.getLogger(__name__)

MAX_REQUEST_LINE_BYTES: Final = 8192
MAX_HEADER_BYTES: Final = 16384
MAX_REQUEST_BODY_BYTES: Final = 8 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS: Final = 5.0
REQUEST_TOTAL_TIMEOUT_SECONDS: Final = 30.0
EXTRA_HANDLER_TIMEOUT_SECONDS: Final = 20.0
MAX_CONCURRENT_CONNECTIONS: Final = 256
HEALTH_RATE_CAPACITY: Final = 120
HEALTH_RATE_REFILL_PER_SECOND: Final = 2.0
HEALTH_RATE_MAX_ENTRIES: Final = 2048

_STATUS_REASONS: Final = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


@dataclass(frozen=True, slots=True)
class HttpRequest:
    """Parsed minimal HTTP request passed to optional API handlers."""

    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes
    client_ip: str = "unknown"


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Response returned by an optional HTTP API handler."""

    status: int
    body: bytes
    content_type: str = "application/json; charset=utf-8"


ExtraHttpHandler = Callable[[HttpRequest], Awaitable[HttpResponse | None]]


class _HealthRateLimiter:
    """Small in-memory token bucket for unauthenticated health probes."""

    def __init__(
        self,
        *,
        capacity: float = HEALTH_RATE_CAPACITY,
        refill_per_second: float = HEALTH_RATE_REFILL_PER_SECOND,
    ) -> None:
        self._capacity = capacity
        self._refill = refill_per_second
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        tokens, updated = self._buckets.get(key, (self._capacity, current))
        tokens = min(self._capacity, tokens + (current - updated) * self._refill)
        allowed = tokens >= 1.0
        if allowed:
            tokens -= 1.0
        self._buckets[key] = (tokens, current)
        if len(self._buckets) > HEALTH_RATE_MAX_ENTRIES:
            self._prune(current)
        return allowed

    def _prune(self, now: float) -> None:
        stale_after = self._capacity / self._refill * 2
        for key in list(self._buckets):
            _, updated = self._buckets[key]
            if now - updated > stale_after:
                del self._buckets[key]


class HealthServer:
    """Serve liveness and readiness probes over a tiny HTTP/1.1 server."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8080,
        ready_check: Callable[[], Awaitable[bool]],
        metrics: Metrics | None = None,
        extra_handler: ExtraHttpHandler | None = None,
        metrics_token: SecretStr | None = None,
        trusted_proxy_networks: tuple[IPv4Network | IPv6Network, ...] = (),
    ) -> None:
        if (
            not host
            or host.strip() != host
            or any(ord(char) < 32 or ord(char) == 127 for char in host)
        ):
            raise ValueError("health host must be a non-empty single line")
        if not 0 <= port <= 65535:
            raise ValueError("health port must be between 0 and 65535")
        self._host = host
        self._port = port
        self._ready_check = ready_check
        self._metrics = metrics
        self._extra_handler = extra_handler
        self._metrics_token = metrics_token
        self._trusted_proxy_networks = trusted_proxy_networks
        self._rate_limiter = _HealthRateLimiter()
        self._active_connections = 0
        self._server: asyncio.AbstractServer | None = None

    @property
    def port(self) -> int:
        """Return the configured or bound TCP port."""
        return self._port

    async def start(self) -> None:
        """Start listening for health requests."""
        if self._server is not None:
            return
        server = await asyncio.start_server(
            self._handle_client,
            self._host,
            self._port,
            limit=MAX_REQUEST_LINE_BYTES,
        )
        self._server = server
        sockets = server.sockets or ()
        if sockets:
            sockname = sockets[0].getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                bound_port = sockname[1]
                if isinstance(bound_port, int):
                    self._port = bound_port

    async def close(self) -> None:
        """Stop accepting requests and close the listener."""
        server = self._server
        self._server = None
        if server is None:
            return
        server.close()
        await server.wait_closed()

    def _is_trusted_proxy(self, peer_ip: str) -> bool:
        if not self._trusted_proxy_networks or peer_ip == "unknown":
            return False
        try:
            address = ip_address(peer_ip)
        except ValueError:
            return False
        return any(address in network for network in self._trusted_proxy_networks)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._active_connections >= MAX_CONCURRENT_CONNECTIONS:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()
            return
        self._active_connections += 1
        try:
            peer = writer.get_extra_info("peername")
            client_ip = (
                str(peer[0])
                if isinstance(peer, tuple) and peer and isinstance(peer[0], str)
                else "unknown"
            )
            response = await asyncio.wait_for(
                self._process_request(reader, client_ip=client_ip),
                timeout=REQUEST_TOTAL_TIMEOUT_SECONDS,
            )
            writer.write(response)
            await writer.drain()
        except (TimeoutError, ConnectionError, ValueError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception("health request failed")
        finally:
            self._active_connections -= 1
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    async def _process_request(
        self,
        reader: asyncio.StreamReader,
        *,
        client_ip: str = "unknown",
    ) -> bytes:
        line = await asyncio.wait_for(reader.readline(), timeout=REQUEST_TIMEOUT_SECONDS)
        if not line:
            return _response(400, "bad request\n")
        total_bytes = len(line)
        headers: dict[str, str] = {}
        while True:
            header = await asyncio.wait_for(
                reader.readline(),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if not header or header in (b"\r\n", b"\n"):
                break
            total_bytes += len(header)
            if total_bytes > MAX_HEADER_BYTES:
                return _response(400, "bad request\n")
            text = header.decode("latin-1").strip()
            if ":" in text:
                name, _, value = text.partition(":")
                headers[name.strip().lower()] = value.strip()
        try:
            method, target, version = line.decode("latin-1").strip().split(" ", 2)
        except ValueError:
            return _response(400, "bad request\n")
        if version not in ("HTTP/1.0", "HTTP/1.1"):
            return _response(400, "bad request\n")
        split_target = urlsplit(target)
        path = split_target.path
        query = {
            key: values[-1]
            for key, values in parse_qs(split_target.query, keep_blank_values=True).items()
            if values
        }
        effective_ip = client_ip
        if self._is_trusted_proxy(client_ip):
            forwarded = headers.get("x-forwarded-for", "")
            parts = [part.strip() for part in forwarded.split(",") if part.strip()]
            if parts:
                effective_ip = parts[-1]
        if path in ("/healthz", "/readyz") and not self._rate_limiter.allow(effective_ip):
            return _response(429, "too many requests\n")
        body = b""
        if "content-length" in headers:
            try:
                content_length = int(headers["content-length"])
            except ValueError:
                return _response(400, "bad request\n")
            if content_length < 0:
                return _response(400, "bad request\n")
            if content_length > MAX_REQUEST_BODY_BYTES:
                return _response(413, "payload too large\n")
            if content_length:
                try:
                    body = await asyncio.wait_for(
                        reader.readexactly(content_length),
                        timeout=REQUEST_TIMEOUT_SECONDS,
                    )
                except (TimeoutError, asyncio.IncompleteReadError):
                    return _response(400, "bad request\n")
        if self._extra_handler is not None:
            try:
                extra_response = await asyncio.wait_for(
                    self._extra_handler(
                        HttpRequest(
                            method=method,
                            path=path,
                            query=query,
                            headers=headers,
                            body=body,
                            client_ip=effective_ip,
                        )
                    ),
                    timeout=EXTRA_HANDLER_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.exception("http api handler failed")
                extra_response = HttpResponse(
                    status=500,
                    body=b'{"success": false, "message": "Internal server error"}',
                )
            if extra_response is not None:
                return _raw_response(
                    extra_response.status,
                    extra_response.body,
                    content_type=extra_response.content_type,
                    head_only=method == "HEAD",
                )
        if method not in ("GET", "HEAD"):
            return _response(
                405,
                "method not allowed\n",
                extra_headers=("Allow: GET, HEAD\r\n",),
            )
        if path == "/healthz":
            return _response(200, "ok\n", head_only=method == "HEAD")
        if path == "/readyz":
            try:
                ready = await self._ready_check()
            except Exception:
                logger.warning("readiness check failed", exc_info=True)
                ready = False
            if ready:
                return _response(200, "ok\n", head_only=method == "HEAD")
            return _response(503, "not ready\n", head_only=method == "HEAD")
        if path == "/metrics" and self._metrics is not None:
            if self._metrics_token is None:
                return _response(404, "not found\n", head_only=method == "HEAD")
            supplied = headers.get("authorization", "")
            expected = f"Bearer {self._metrics_token.get_secret_value()}"
            if not hmac.compare_digest(supplied, expected):
                return _response(401, "unauthorized\n", head_only=method == "HEAD")
            body, content_type = self._metrics.render()
            return _raw_response(
                200,
                body,
                content_type=content_type,
                head_only=method == "HEAD",
            )
        return _response(404, "not found\n", head_only=method == "HEAD")


def _response(
    status: int,
    body: str,
    *,
    extra_headers: tuple[str, ...] = (),
    head_only: bool = False,
) -> bytes:
    return _raw_response(
        status,
        body.encode("utf-8"),
        content_type="text/plain; charset=utf-8",
        extra_headers=extra_headers,
        head_only=head_only,
    )


def _raw_response(
    status: int,
    body: bytes,
    *,
    content_type: str,
    extra_headers: tuple[str, ...] = (),
    head_only: bool = False,
) -> bytes:
    reason = _STATUS_REASONS.get(status, "Error")
    headers = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n" + "".join(extra_headers) + "\r\n"
    )
    payload = headers.encode("latin-1")
    if head_only:
        return payload
    return payload + body


def create_ready_check(
    database: Database,
    redis: AsyncRedis,
    metrics: Metrics | None = None,
) -> Callable[[], Awaitable[bool]]:
    """Build a readiness probe that checks PostgreSQL and Redis reachability."""

    async def ready() -> bool:
        ready_value = False
        try:
            async with database.acquire() as connection:
                value = await connection.fetchval("SELECT 1")
            if value == 1:
                pong = await redis.ping()
                ready_value = bool(pong)
        except Exception:
            logger.warning("readiness check failed", exc_info=True)
            ready_value = False
        if metrics is not None:
            metrics.set_ready(ready_value)
        return ready_value

    return ready
