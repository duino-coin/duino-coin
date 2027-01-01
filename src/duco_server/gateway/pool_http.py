"""HTTP endpoints used by duco-pools-rs: /pool_sync/ and /poolsyncdata/*."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final

from duco_server.domain.pools import verify_pool_secret
from duco_server.gateway.health import HttpRequest, HttpResponse
from duco_server.gateway.ratelimit import (
    DEFAULT_POOL_AUTH_FAILURE_POLICY,
    DEFAULT_POOL_SYNC_POLICY,
    RateLimitPolicy,
    pool_rate_identity,
)
from duco_server.infra.metrics import Metrics
from duco_server.infra.pool_settlement import PoolSettlementService
from duco_server.infra.repos.pools import PoolsRepository
from duco_server.infra.repos.users import UserRepository

if TYPE_CHECKING:
    from duco_server.gateway.ratelimit import RateLimiter

POOL_HTTP_RATE_CAPACITY: Final = 120
POOL_HTTP_RATE_REFILL_PER_SECOND: Final = 2.0
_NONCE_RE: Final = re.compile(r"^[A-Za-z0-9_.-]{8,128}$")

logger = logging.getLogger(__name__)

_BOUNDARY_RE: Final = re.compile(r'boundary=(?:"([^"]+)"|([^;]+))', re.IGNORECASE)


class PoolSyncHttpHandler:
    """Compatibility HTTP API for web pools (daddypools backend endpoints)."""

    def __init__(
        self,
        *,
        pools: PoolsRepository,
        settlement: PoolSettlementService,
        users: UserRepository,
        curve_file: Path | None = None,
        metrics: Metrics | None = None,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self._pools = pools
        self._settlement = settlement
        self._users = users
        self._curve_file = curve_file
        self._metrics = metrics
        self._rate_limiter = rate_limiter

    async def __call__(self, request: HttpRequest) -> HttpResponse | None:
        if request.path == "/poolsyncdata/curve.json":
            return self._curve_response()
        if request.path == "/poolsyncdata/bans.json":
            return await self._bans_response()
        if request.path == "/pool_sync/":
            return await self._pool_sync(request)
        return None

    def _curve_response(self) -> HttpResponse:
        path = self._curve_file
        if path is None or not path.is_file():
            return _json(404, False, "curve.json not configured")
        try:
            content = path.read_bytes()
            json.loads(content)
        except (OSError, ValueError) as exc:
            logger.warning("failed to load curve file %s: %s", path, exc)
            return _json(500, False, "curve.json unavailable")
        return HttpResponse(
            status=200,
            body=content,
            content_type="application/json; charset=utf-8",
        )

    async def _bans_response(self) -> HttpResponse:
        try:
            usernames: Sequence[str] = await self._users.list_banned_usernames()
        except Exception:
            logger.exception("failed to load banned usernames")
            return _json(500, False, "bans unavailable")
        return HttpResponse(
            status=200,
            body=json.dumps(list(usernames), ensure_ascii=False).encode("utf-8"),
            content_type="application/json; charset=utf-8",
        )

    async def _pool_sync(self, request: HttpRequest) -> HttpResponse:
        if request.method not in ("GET", "POST"):
            return _json(405, False, "Method not allowed")
        query = request.query
        pool_id = query.get("identifier", "").strip()
        name = query.get("name", "").strip()
        client_ip = _client_ip(request)
        if self._rate_limiter is not None:
            ip_limited = await self._rate_limiter.check(
                "pool_http_ip",
                client_ip,
                policy=DEFAULT_POOL_SYNC_POLICY,
            )
            if not ip_limited.allowed:
                return _json(429, False, "Too many requests")
        if not pool_id:
            return _json(200, False, "No pool ID")
        if not name:
            return _json(200, False, "No pool name")
        target = await self._pools.get_settlement_target(pool_id)
        if target is None or target.name != name:
            return _json(
                200,
                False,
                "Invalid name or pool ID or the name does not match the identifier",
            )
        pool_secret = ""
        auth_lookup = getattr(self._pools, "get_pool_auth", None)
        if callable(auth_lookup):
            auth = await auth_lookup(pool_id)
            if auth is None:
                return _json(200, False, "Invalid pool credentials")
            if auth.secret_hash is not None:
                if self._rate_limiter is not None:
                    fail_limited = await self._rate_limiter.check(
                        "pool_http_fail",
                        client_ip,
                        policy=DEFAULT_POOL_AUTH_FAILURE_POLICY,
                    )
                    if not fail_limited.allowed:
                        return _json(429, False, "Too many requests")
                pool_secret = request.headers.get("x-pool-secret", "").strip()
                if not pool_secret or not verify_pool_secret(pool_secret, auth.secret_hash):
                    return _json(200, False, "Invalid pool credentials")
        if self._rate_limiter is not None:
            limited = await self._rate_limiter.check(
                "pool_http",
                pool_rate_identity(pool_id),
                policy=RateLimitPolicy(
                    capacity=POOL_HTTP_RATE_CAPACITY,
                    refill_per_second=POOL_HTTP_RATE_REFILL_PER_SECOND,
                ),
            )
            if not limited.allowed:
                return _json(429, False, "Too many requests")
        try:
            port = int(query.get("port", "0"))
            block_increase = int(query.get("blockIncrease", "0"))
            cpu = float(query.get("cpu", "0"))
            ram = float(query.get("ram", "0"))
            connections = int(query.get("connections", "0"))
        except ValueError:
            return _json(200, False, "Invalid data")
        if (
            not 1 <= port <= 65535
            or not 0 <= block_increase <= 1_000_000
            or not math.isfinite(cpu)
            or not math.isfinite(ram)
            or cpu < 0
            or cpu > 1_000_000
            or ram < 0
            or ram > 1_000_000
            or connections < 0
            or connections > 2_147_483_647
        ):
            return _json(200, False, "Invalid data")

        # The host is fixed at registration; query parameters cannot change it.
        host = target.host

        nonce_consumed = False
        nonce_value = ""
        if request.method == "GET" and pool_secret:
            nonce_value = request.headers.get("x-pool-nonce", "").strip()
            signature = request.headers.get("x-pool-signature", "").strip()
            if not _NONCE_RE.fullmatch(nonce_value) or not re.fullmatch(
                r"[0-9a-fA-F]{64}",
                signature,
            ):
                return _json(200, False, "Invalid settlement signature")
            message = _settlement_signature_message(
                "GET",
                pool_id,
                "",
                nonce_value,
                query,
                b"",
                None,
            )
            expected = hmac.new(
                pool_secret.encode("utf-8"),
                message,
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected, signature.lower()):
                return _json(200, False, "Invalid settlement signature")
            consume_nonce = getattr(self._pools, "consume_settlement_nonce", None)
            if callable(consume_nonce) and not await consume_nonce(pool_id, nonce_value):
                return _json(200, False, "Settlement nonce already used")
            nonce_consumed = True

        if request.method == "POST":
            try:
                files = _parse_multipart(
                    request.headers.get("content-type", ""),
                    request.body,
                )
                rewards_bytes = files.get("rewards")
                workers_bytes = files.get("workers")
                if rewards_bytes is None:
                    raise ValueError("missing rewards file")
                rewards_payload: object = json.loads(
                    rewards_bytes.decode("utf-8"),
                    parse_constant=_reject_json_constant,
                )
                workers_payload: object | None = None
                if workers_bytes is not None:
                    workers_payload = json.loads(
                        workers_bytes.decode("utf-8"),
                        parse_constant=_reject_json_constant,
                    )
                batch_id_bytes = files.get("batch_id")
                batch_id = (
                    batch_id_bytes.decode("utf-8").strip()
                    if batch_id_bytes is not None
                    else (query.get("batch_id") or query.get("batchId") or None)
                )
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                logger.warning("invalid pool sync upload for %s: %s", target.name, exc)
                if isinstance(exc, ValueError) and str(exc) == "missing rewards file":
                    return _json(200, False, "Invalid data: missing rewards file")
                return _json(200, False, "Invalid data")
            if pool_secret:
                nonce = request.headers.get("x-pool-nonce", "").strip()
                signature = request.headers.get("x-pool-signature", "").strip()
                if (
                    not batch_id
                    or not _NONCE_RE.fullmatch(nonce)
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", signature)
                ):
                    return _json(200, False, "Invalid settlement signature")
                message = _settlement_signature_message(
                    "POST",
                    pool_id,
                    batch_id,
                    nonce,
                    query,
                    rewards_bytes,
                    workers_bytes,
                )
                expected = hmac.new(
                    pool_secret.encode("utf-8"),
                    message,
                    hashlib.sha256,
                ).hexdigest()
                if not hmac.compare_digest(expected, signature.lower()):
                    return _json(200, False, "Invalid settlement signature")
                consume_nonce = getattr(self._pools, "consume_settlement_nonce", None)
                if callable(consume_nonce) and not await consume_nonce(pool_id, nonce):
                    return _json(200, False, "Settlement nonce already used")
            try:
                outcome = await self._settlement.settle_uploaded(
                    pool_id,
                    rewards_payload=rewards_payload,
                    workers_payload=workers_payload,
                    batch_id=batch_id,
                )
            except Exception:
                logger.exception("pool settlement upload failed for %s", target.name)
                if pool_secret:
                    await self._release_nonce(pool_id, request)
                return _json(200, False, "Sync error: settlement failed")
            except asyncio.CancelledError:
                if pool_secret:
                    await asyncio.shield(self._release_nonce(pool_id, request))
                raise
            if not await self._record_sync(
                pool_id, host, port, cpu, ram, connections, block_increase
            ):
                return _json(200, False, "Sync error: pool not found")
            return HttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "success": True,
                        "message": "SyncOK",
                        "credited": outcome.credited,
                        "skipped": outcome.skipped,
                        "workers_settled": outcome.workers_settled,
                    }
                ).encode("utf-8"),
                content_type="application/json; charset=utf-8",
            )
        if not await self._record_sync(pool_id, host, port, cpu, ram, connections, block_increase):
            if nonce_consumed and nonce_value:
                await self._release_nonce_value(pool_id, nonce_value)
            return _json(200, False, "Invalid name or pool ID")
        return _json(200, True, "SyncOK")

    async def _release_nonce(self, pool_id: str, request: HttpRequest) -> None:
        await self._release_nonce_value(
            pool_id,
            request.headers.get("x-pool-nonce", "").strip(),
        )

    async def _release_nonce_value(self, pool_id: str, nonce: str) -> None:
        release_nonce = getattr(self._pools, "release_settlement_nonce", None)
        if callable(release_nonce) and nonce:
            try:
                await release_nonce(pool_id, nonce)
            except Exception:
                logger.warning("failed to release settlement nonce", exc_info=True)

    async def _record_sync(
        self,
        pool_id: str,
        host: str,
        port: int,
        cpu: float,
        ram: float,
        connections: int,
        block_increase: int,
    ) -> bool:
        if not await self._pools.login_pool(identifier=pool_id, host=host, port=port):
            return False
        if not await self._pools.record_sync(
            identifier=pool_id,
            cpu=cpu,
            ram=ram,
            connections=connections,
            block_increase=block_increase,
        ):
            return False
        if self._metrics is not None:
            target = await self._pools.get_settlement_target(pool_id)
            self._metrics.record_pool_sync(target.name if target is not None else "unknown")
        return True


def _client_ip(request: HttpRequest) -> str:
    return request.client_ip or "unknown"


def _settlement_signature_message(
    method: str,
    pool_id: str,
    batch_id: str,
    nonce: str,
    query: dict[str, str],
    rewards_bytes: bytes,
    workers_bytes: bytes | None,
) -> bytes:
    telemetry = "\n".join(
        query.get(key, "") for key in ("name", "port", "blockIncrease", "cpu", "ram", "connections")
    )
    header = f"{method}\n{pool_id}\n{batch_id}\n{nonce}\n{telemetry}\n".encode()
    return header + rewards_bytes + b"\n" + (workers_bytes or b"")


def _reject_json_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _json(status: int, success: bool, message: str) -> HttpResponse:
    return HttpResponse(
        status=status,
        body=json.dumps({"success": success, "message": message}).encode("utf-8"),
        content_type="application/json; charset=utf-8",
    )


def _parse_multipart(content_type: str, body: bytes) -> dict[str, bytes]:
    if "multipart/form-data" not in content_type.lower():
        raise ValueError("expected multipart/form-data")
    match = _BOUNDARY_RE.search(content_type)
    if not match:
        raise ValueError("missing multipart boundary")
    boundary = (match.group(1) or match.group(2)).strip().encode("latin-1")
    delimiter = b"--" + boundary
    files: dict[str, bytes] = {}
    for part in body.split(delimiter)[1:]:
        if part.startswith(b"--"):
            break
        part = part.removeprefix(b"\r\n")
        header_block, separator, content = part.partition(b"\r\n\r\n")
        if not separator:
            continue
        headers = header_block.decode("latin-1")
        name_match = re.search(r'name="([^"]+)"', headers)
        if not name_match:
            continue
        if content.endswith(b"\r\n"):
            content = content[:-2]
        files[name_match.group(1)] = content
    return files
