"""HTTP endpoints used by duco-pools-rs: /pool_sync/ and /poolsyncdata/*."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from duco_server.gateway.health import HttpRequest, HttpResponse
from duco_server.infra.metrics import Metrics
from duco_server.infra.pool_settlement import PoolSettlementService
from duco_server.infra.repos.pools import PoolsRepository
from duco_server.infra.repos.users import UserRepository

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
    ) -> None:
        self._pools = pools
        self._settlement = settlement
        self._users = users
        self._curve_file = curve_file
        self._metrics = metrics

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
            or ram < 0
            or connections < 0
        ):
            return _json(200, False, "Invalid data")

        # The host is fixed at registration; query parameters cannot change it.
        host = target.host
        if not await self._pools.login_pool(identifier=pool_id, host=host, port=port):
            return _json(200, False, "Invalid name or pool ID")
        if not await self._pools.record_sync(
            identifier=pool_id,
            cpu=cpu,
            ram=ram,
            connections=connections,
            block_increase=block_increase,
        ):
            return _json(200, False, "Sync error: pool not found")
        if self._metrics is not None:
            self._metrics.record_pool_sync(target.name)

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
            try:
                outcome = await self._settlement.settle_uploaded(
                    pool_id,
                    rewards_payload=rewards_payload,
                    workers_payload=workers_payload,
                    batch_id=batch_id,
                )
            except Exception:
                logger.exception("pool settlement upload failed for %s", target.name)
                return _json(200, False, "Sync error: settlement failed")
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
        return _json(200, True, "SyncOK")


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
