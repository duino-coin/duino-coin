"""Pool reward and worker settlement from legacy pool JSON endpoints."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Final, Protocol
from urllib.parse import quote

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from duco_server.domain.mining import InvalidMinerSessionError, MinerHeartbeat
from duco_server.domain.pools import (
    MAX_REWARD_BATCH_ENTRIES,
    MAX_WORKERS_PER_PAYLOAD,
    InvalidPoolIdentifierError,
    InvalidRewardBatchError,
    PoolRewardBatch,
    PoolRewardEntry,
    validate_pool_identifier,
)
from duco_server.infra.repos.pools import PoolSettlementTarget, PoolsRepository
from duco_server.infra.repos.transactions import (
    RewardCreditResult,
    TransactionRepository,
)
from duco_server.workers.miner_registry import MinerRegistryWorker

logger = logging.getLogger(__name__)

DEFAULT_SETTLEMENT_TIMEOUT_SECONDS: Final = 15.0
MAX_SETTLEMENT_PAYLOAD_BYTES: Final = 1024 * 1024


class PoolSettlementError(RuntimeError):
    """A pool settlement endpoint returned unusable data."""


class BalanceInvalidator(Protocol):
    """Minimal balance-cache interface used after credits."""

    async def invalidate(self, username: str) -> None: ...


class _RewardEntryPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    entry_id: str = Field(alias="id")
    username: str
    amount: Decimal


class _RewardBatchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str
    entries: list[object]


class _WorkerPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    thread_id: str = Field(
        validation_alias=AliasChoices("threadid", "thread_id"),
    )
    username: str
    hashrate: float = 0.0
    sharetime: float | None = None
    accepted: int = 0
    rejected: int = 0
    diff: int | None = None
    software: str | None = None
    identifier: str | None = None
    algorithm: str | None = None
    pool: str | None = None
    walletid: str | None = None
    threads: int | None = None
    kolkaid: int | None = None
    ping: int = 0
    iot: str | None = None
    sharerate: int | None = None
    ip: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedWorkers:
    """Worker heartbeats and count of skipped malformed entries."""

    heartbeats: tuple[MinerHeartbeat, ...]
    skipped: int


@dataclass(frozen=True, slots=True)
class PoolSettlementResult:
    """Counts from one pool settlement cycle."""

    batch_id: str
    credited: int
    skipped: int
    workers_settled: int
    workers_skipped: int


def parse_reward_batch(
    raw: object,
    *,
    batch_id: str | None = None,
) -> PoolRewardBatch:
    """Validate rewards JSON (batch schema or legacy `username -> reward` map)."""
    if isinstance(raw, dict) and "batch_id" not in raw and "entries" not in raw:
        return _parse_legacy_rewards(raw, batch_id=batch_id)
    try:
        model = _RewardBatchPayload.model_validate(raw)
    except ValidationError as exc:
        raise PoolSettlementError("invalid rewards payload") from exc
    if len(model.entries) > MAX_REWARD_BATCH_ENTRIES:
        raise PoolSettlementError("invalid rewards payload: too many entries")
    entries: list[PoolRewardEntry] = []
    seen_entry_ids: set[str] = set()
    skipped = 0
    for item in model.entries:
        try:
            entry_payload = _RewardEntryPayload.model_validate(item)
            entry = PoolRewardEntry(
                entry_id=entry_payload.entry_id,
                username=entry_payload.username,
                amount=entry_payload.amount,
            )
        except (ValidationError, InvalidRewardBatchError):
            skipped += 1
            continue
        if entry.entry_id in seen_entry_ids:
            skipped += 1
            continue
        seen_entry_ids.add(entry.entry_id)
        entries.append(entry)
    try:
        return PoolRewardBatch(
            batch_id=model.batch_id,
            entries=tuple(entries),
            skipped=skipped,
        )
    except InvalidRewardBatchError as exc:
        raise PoolSettlementError(f"invalid reward batch: {exc}") from exc


def _parse_legacy_rewards(
    raw: dict[object, object],
    *,
    batch_id: str | None,
) -> PoolRewardBatch:
    if batch_id is None:
        raise PoolSettlementError("legacy rewards payload requires an explicit batch_id")
    resolved_batch = batch_id
    entries: list[PoolRewardEntry] = []
    skipped = 0
    for username_key, amount_value in raw.items():
        username = str(username_key)
        if isinstance(amount_value, bool) or not isinstance(
            amount_value, (int, float, str, Decimal)
        ):
            skipped += 1
            continue
        try:
            amount = Decimal(str(amount_value))
        except InvalidOperation:
            skipped += 1
            continue
        if not amount.is_finite():
            skipped += 1
            continue
        if amount <= 0:
            continue
        try:
            entries.append(
                PoolRewardEntry(
                    entry_id=username,
                    username=username,
                    amount=amount,
                )
            )
        except InvalidRewardBatchError:
            skipped += 1
    try:
        return PoolRewardBatch(
            batch_id=resolved_batch,
            entries=tuple(entries),
            skipped=skipped,
        )
    except InvalidRewardBatchError as exc:
        raise PoolSettlementError(f"invalid reward batch: {exc}") from exc


def parse_workers_payload(raw: object) -> ParsedWorkers:
    """Accept a `threadid -> worker` mapping or a list of worker objects."""
    items: list[object]
    if isinstance(raw, dict):
        items = []
        for key, value in raw.items():
            if not isinstance(value, dict):
                items.append(value)
                continue
            worker = dict(value)
            worker.setdefault("threadid", str(key))
            items.append(worker)
    elif isinstance(raw, list):
        items = list(raw)
    else:
        raise PoolSettlementError("workers payload must be a JSON object or array")
    if len(items) > MAX_WORKERS_PER_PAYLOAD:
        raise PoolSettlementError("workers payload has too many entries")

    heartbeats: list[MinerHeartbeat] = []
    skipped = 0
    for item in items:
        try:
            if isinstance(item, dict) and "u" in item and "username" not in item:
                heartbeats.append(_parse_legacy_worker(item))
                continue
            payload = _WorkerPayload.model_validate(item)
            heartbeats.append(
                MinerHeartbeat(
                    thread_id=payload.thread_id,
                    username=payload.username,
                    hashrate=payload.hashrate,
                    sharetime=payload.sharetime,
                    accepted=payload.accepted,
                    rejected=payload.rejected,
                    diff=payload.diff,
                    software=payload.software,
                    identifier=payload.identifier,
                    algorithm=payload.algorithm,
                    pool=payload.pool,
                    walletid=payload.walletid,
                    threads=payload.threads,
                    kolkaid=payload.kolkaid,
                    ping=payload.ping,
                    iot=payload.iot,
                    sharerate=payload.sharerate,
                    ip=payload.ip,
                )
            )
        except (ValidationError, InvalidMinerSessionError, TypeError, ValueError):
            skipped += 1
    return ParsedWorkers(heartbeats=tuple(heartbeats), skipped=skipped)


def _parse_legacy_worker(item: dict[object, object]) -> MinerHeartbeat:
    def text(key: str) -> str | None:
        value = item.get(key)
        if value is None:
            return None
        rendered = str(value)
        return rendered or None

    def optional_int(key: str) -> int | None:
        value = item.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(float(str(value)))
        except (TypeError, ValueError):
            return None

    thread_id = text("threadid") or text("thread_id")
    if thread_id is None:
        raise ValueError("missing legacy threadid")
    hashrate = item.get("h", 0.0)
    ping = item.get("pg", 0)
    return MinerHeartbeat(
        thread_id=thread_id,
        username=str(item.get("u", "")),
        hashrate=float(str(hashrate)) if hashrate is not None else 0.0,
        sharetime=(float(str(item["s"])) if item.get("s") is not None else None),
        accepted=optional_int("a") or 0,
        rejected=optional_int("r") or 0,
        diff=optional_int("d"),
        software=text("sft"),
        identifier=text("id"),
        algorithm=text("al"),
        pool=text("p"),
        walletid=text("wd"),
        threads=optional_int("c"),
        kolkaid=optional_int("k"),
        ping=int(float(str(ping))) if ping is not None else 0,
        iot=text("it"),
        sharerate=None,
        ip=text("ip"),
    )


def _target_base_url(target: PoolSettlementTarget) -> str:
    host = target.host.strip()
    scheme = "https" if target.migrated else "http"
    if host.startswith(("http://", "https://")):
        scheme, _, host = host.partition("://")
    if (
        not host
        or any(char in host for char in "/?#@\\ ")
        or any(ord(char) < 32 or ord(char) == 127 for char in host)
    ):
        raise PoolSettlementError("invalid pool host")
    if target.migrated and scheme != "https":
        raise PoolSettlementError("migrated pool settlement requires https")
    return f"{scheme}://{host}"


class PoolSettlementService:
    """Fetch rewards/workers JSON for a pool and persist the settlement."""

    def __init__(
        self,
        *,
        pools: PoolsRepository,
        transactions: TransactionRepository,
        registry: MinerRegistryWorker,
        client: httpx.AsyncClient,
        balances: BalanceInvalidator | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._pools = pools
        self._transactions = transactions
        self._registry = registry
        self._client = client
        self._balances = balances
        self._clock = clock

    async def settle(self, pool_id: str) -> PoolSettlementResult | None:
        """Settle one pool; returns None when the pool has no fetchable target."""
        try:
            validated_pool = validate_pool_identifier(pool_id)
        except InvalidPoolIdentifierError as exc:
            raise PoolSettlementError("invalid pool identifier") from exc
        target = await self._pools.get_settlement_target(validated_pool)
        if target is None:
            logger.warning("pool has no settlement target")
            return None
        base_url = _target_base_url(target)
        encoded_name = quote(target.name, safe="")
        rewards_url = f"{base_url}/rewards_{encoded_name}.json"
        workers_url = f"{base_url}/workers_{encoded_name}.json"

        rewards_raw = await self._fetch_json(rewards_url)
        workers_raw: object | None = None
        try:
            workers_raw = await self._fetch_json(workers_url)
        except Exception as exc:
            logger.warning(
                "worker fetch failed for pool %s: %s",
                validated_pool,
                exc,
            )
        return await self.settle_uploaded(
            validated_pool,
            rewards_payload=rewards_raw,
            workers_payload=workers_raw,
        )

    async def settle_uploaded(
        self,
        pool_id: str,
        *,
        rewards_payload: object,
        workers_payload: object | None = None,
        batch_id: str | None = None,
    ) -> PoolSettlementResult:
        """Settle uploaded/multipart pool payloads (batch schema or legacy maps)."""
        try:
            validated_pool = validate_pool_identifier(pool_id)
        except InvalidPoolIdentifierError as exc:
            raise PoolSettlementError("invalid pool identifier") from exc
        pool_name = await self._get_pool_name(validated_pool)
        batch = parse_reward_batch(rewards_payload, batch_id=batch_id)
        credit: RewardCreditResult = await self._transactions.credit_pool_rewards(
            pool_id=validated_pool,
            pool_name=pool_name,
            batch=batch,
        )
        if self._balances is not None and credit.credited:
            for username in {entry.username for entry in batch.entries}:
                try:
                    await self._balances.invalidate(username)
                except Exception:
                    logger.warning("failed to invalidate balance cache for %s", username)
        workers_settled = 0
        workers_skipped = 0
        if workers_payload is not None:
            try:
                parsed_workers = parse_workers_payload(workers_payload)
                workers_skipped = parsed_workers.skipped
                capacity_check = getattr(self._registry, "check_pool_capacity", None)
                if callable(capacity_check):
                    await capacity_check(validated_pool, len(parsed_workers.heartbeats))
                for heartbeat in parsed_workers.heartbeats:
                    await self._registry.touch(heartbeat, pool_id=validated_pool)
                    workers_settled += 1
            except Exception as exc:
                logger.warning(
                    "worker settlement failed for pool %s: %s",
                    validated_pool,
                    exc,
                )
        logger.info(
            "pool %s batch %s settled: credited=%d skipped=%d workers=%d",
            pool_name,
            batch.batch_id,
            credit.credited,
            credit.skipped,
            workers_settled,
        )
        return PoolSettlementResult(
            batch_id=batch.batch_id,
            credited=credit.credited,
            skipped=credit.skipped + batch.skipped,
            workers_settled=workers_settled,
            workers_skipped=workers_skipped,
        )

    async def _get_pool_name(self, validated_pool: str) -> str:
        getter = getattr(self._pools, "get_pool_name", None)
        if callable(getter):
            name = await getter(validated_pool)
            if name:
                return str(name)
            raise PoolSettlementError("pool not found or disabled")
        target = await self._pools.get_settlement_target(validated_pool)
        if target is None:
            raise PoolSettlementError("pool not found or disabled")
        return target.name

    async def _fetch_json(self, url: str) -> object:
        payload = bytearray()
        try:
            async with self._client.stream("GET", url) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    if len(payload) + len(chunk) > MAX_SETTLEMENT_PAYLOAD_BYTES:
                        raise PoolSettlementError(f"payload too large from {url}")
                    payload.extend(chunk)
        except httpx.HTTPError as exc:
            raise PoolSettlementError(f"failed to fetch {url}: {exc}") from exc
        try:
            return json.loads(payload)
        except ValueError as exc:
            raise PoolSettlementError(f"non-JSON response from {url}") from exc
