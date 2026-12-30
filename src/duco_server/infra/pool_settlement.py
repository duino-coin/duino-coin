"""Pool reward and worker settlement from legacy pool JSON endpoints."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final
from urllib.parse import quote

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from duco_server.domain.mining import InvalidMinerSessionError, MinerHeartbeat
from duco_server.domain.pools import (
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


class _RewardEntryPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    entry_id: str = Field(alias="id")
    username: str
    amount: Decimal


class _RewardBatchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str
    entries: list[_RewardEntryPayload]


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


def parse_reward_batch(raw: object) -> PoolRewardBatch:
    """Validate a `rewards_*.json` payload into a domain batch."""
    try:
        model = _RewardBatchPayload.model_validate(raw)
    except ValidationError as exc:
        raise PoolSettlementError("invalid rewards payload") from exc
    entries: list[PoolRewardEntry] = []
    for item in model.entries:
        try:
            entries.append(
                PoolRewardEntry(
                    entry_id=item.entry_id,
                    username=item.username,
                    amount=item.amount,
                )
            )
        except InvalidRewardBatchError as exc:
            raise PoolSettlementError(f"invalid reward entry: {exc}") from exc
    try:
        return PoolRewardBatch(batch_id=model.batch_id, entries=tuple(entries))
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

    heartbeats: list[MinerHeartbeat] = []
    skipped = 0
    for item in items:
        try:
            payload = _WorkerPayload.model_validate(item)
        except ValidationError:
            skipped += 1
            continue
        try:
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
        except InvalidMinerSessionError:
            skipped += 1
    return ParsedWorkers(heartbeats=tuple(heartbeats), skipped=skipped)


def _target_base_url(target: PoolSettlementTarget) -> str:
    if target.host.startswith(("http://", "https://")):
        return target.host.rstrip("/")
    return f"http://{target.host}"


class PoolSettlementService:
    """Fetch rewards/workers JSON for a pool and persist the settlement."""

    def __init__(
        self,
        *,
        pools: PoolsRepository,
        transactions: TransactionRepository,
        registry: MinerRegistryWorker,
        client: httpx.AsyncClient,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._pools = pools
        self._transactions = transactions
        self._registry = registry
        self._client = client
        self._clock = clock

    async def settle(self, pool_id: str) -> PoolSettlementResult | None:
        """Settle one pool; returns None when the pool has no fetchable target."""
        try:
            validated_pool = validate_pool_identifier(pool_id)
        except InvalidPoolIdentifierError as exc:
            raise PoolSettlementError("invalid pool identifier") from exc
        target = await self._pools.get_settlement_target(validated_pool)
        if target is None:
            logger.warning("pool %s has no settlement target", validated_pool)
            return None
        base_url = _target_base_url(target)
        encoded_name = quote(target.name, safe="")
        rewards_url = f"{base_url}/rewards_{encoded_name}.json"
        workers_url = f"{base_url}/workers_{encoded_name}.json"

        rewards_raw = await self._fetch_json(rewards_url)
        batch = parse_reward_batch(rewards_raw)
        credit: RewardCreditResult = await self._transactions.credit_pool_rewards(
            pool_id=validated_pool,
            batch=batch,
        )

        workers_settled = 0
        workers_skipped = 0
        try:
            workers_raw = await self._fetch_json(workers_url)
            parsed_workers = parse_workers_payload(workers_raw)
            workers_skipped = parsed_workers.skipped
            for heartbeat in parsed_workers.heartbeats:
                await self._registry.touch(heartbeat)
                workers_settled += 1
        except Exception as exc:
            logger.warning(
                "worker settlement failed for pool %s: %s",
                validated_pool,
                exc,
            )

        logger.info(
            "pool %s batch %s settled: credited=%d skipped=%d workers=%d",
            validated_pool,
            batch.batch_id,
            credit.credited,
            credit.skipped,
            workers_settled,
        )
        return PoolSettlementResult(
            batch_id=batch.batch_id,
            credited=credit.credited,
            skipped=credit.skipped,
            workers_settled=workers_settled,
            workers_skipped=workers_skipped,
        )

    async def _fetch_json(self, url: str) -> object:
        try:
            response = await self._client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PoolSettlementError(f"failed to fetch {url}: {exc}") from exc
        if len(response.content) > MAX_SETTLEMENT_PAYLOAD_BYTES:
            raise PoolSettlementError(f"payload too large from {url}")
        try:
            return response.json()
        except ValueError as exc:
            raise PoolSettlementError(f"non-JSON response from {url}") from exc
