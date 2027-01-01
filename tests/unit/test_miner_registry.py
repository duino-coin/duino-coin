"""Tests for the active miner registry worker."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from duco_server.domain.mining import MinerHeartbeat
from duco_server.workers.miner_registry import (
    DEFAULT_MINER_TTL_SECONDS,
    DEFAULT_SWEEP_INTERVAL_SECONDS,
    MinerRegistryWorker,
    build_parser,
)


@dataclass
class FakeRepository:
    """Miner session repository fake recording heartbeats and expiry sweeps."""

    expired: tuple[str, ...] = ()
    upsert_calls: list[tuple[MinerHeartbeat, datetime, datetime]] = field(default_factory=list)
    delete_calls: list[datetime] = field(default_factory=list)

    async def upsert_session(
        self,
        heartbeat: MinerHeartbeat,
        *,
        last_seen: datetime,
        expires_at: datetime,
        pool_id: str | None = None,
    ) -> None:
        del pool_id
        self.upsert_calls.append((heartbeat, last_seen, expires_at))

    async def count_active_for_pool(self, pool_id: str, *, now: datetime) -> int:
        del pool_id, now
        return 0

    async def delete_expired(self, *, now: datetime) -> tuple[str, ...]:
        self.delete_calls.append(now)
        return self.expired


@dataclass
class FakeRedis:
    """Redis fake recording SET and DEL operations."""

    set_calls: list[tuple[str, str, int]] = field(default_factory=list)
    delete_calls: list[tuple[str, ...]] = field(default_factory=list)
    set_error: Exception | None = None
    delete_error: Exception | None = None

    async def set(self, name: str, value: str, *, ex: int) -> bool:
        self.set_calls.append((name, value, ex))
        if self.set_error is not None:
            raise self.set_error
        return True

    async def delete(self, *names: str) -> int:
        self.delete_calls.append(names)
        if self.delete_error is not None:
            raise self.delete_error
        return len(names)


NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _worker(
    repository: FakeRepository,
    redis: FakeRedis,
    *,
    ttl_seconds: int = DEFAULT_MINER_TTL_SECONDS,
    interval_seconds: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
) -> MinerRegistryWorker:
    return MinerRegistryWorker(
        repository=repository,  # type: ignore[arg-type]
        redis=redis,  # type: ignore[arg-type]
        ttl_seconds=ttl_seconds,
        interval_seconds=interval_seconds,
        clock=lambda: NOW,
    )


async def test_touch_upserts_session_and_caches_miner_with_ttl() -> None:
    repository = FakeRepository()
    redis = FakeRedis()
    worker = _worker(repository, redis)
    heartbeat = MinerHeartbeat(
        thread_id="thread-1",
        username="alice",
        hashrate=42.5,
        accepted=3,
        ip="127.0.0.1",
    )

    expires_at = await worker.touch(heartbeat)

    expected_expires = NOW + timedelta(seconds=DEFAULT_MINER_TTL_SECONDS)
    assert expires_at == expected_expires
    assert repository.upsert_calls == [(heartbeat, NOW, expected_expires)]
    assert len(redis.set_calls) == 1
    key, raw_value, ttl = redis.set_calls[0]
    assert key == "miner:thread-1"
    assert ttl == DEFAULT_MINER_TTL_SECONDS
    payload: dict[str, Any] = json.loads(raw_value)
    assert payload["threadid"] == "thread-1"
    assert payload["username"] == "alice"
    assert payload["hashrate"] == 42.5
    assert payload["accepted"] == 3
    assert payload["ip"] == "127.0.0.1"
    assert payload["last_seen"] == NOW.isoformat()
    assert payload["expires_at"] == expected_expires.isoformat()


async def test_touch_overrides_ttl_and_survives_redis_failure() -> None:
    repository = FakeRepository()
    redis = FakeRedis(set_error=RuntimeError("redis down"))
    worker = _worker(repository, redis)
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice")

    expires_at = await worker.touch(heartbeat, ttl_seconds=30)

    assert expires_at == NOW + timedelta(seconds=30)
    assert repository.upsert_calls[0][2] == NOW + timedelta(seconds=30)
    assert redis.set_calls[0][2] == 30


async def test_touch_rejects_invalid_ttl_before_writing() -> None:
    repository = FakeRepository()
    redis = FakeRedis()
    worker = _worker(repository, redis)
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice")

    with pytest.raises(ValueError, match="TTL"):
        await worker.touch(heartbeat, ttl_seconds=0)

    assert repository.upsert_calls == []
    assert redis.set_calls == []


async def test_run_once_deletes_expired_sessions_and_cache_entries() -> None:
    repository = FakeRepository(expired=("thread-1", "thread-2"))
    redis = FakeRedis()
    worker = _worker(repository, redis)

    expired_count = await worker.run_once()

    assert expired_count == 2
    assert repository.delete_calls == [NOW]
    assert redis.delete_calls == [("miner:thread-1", "miner:thread-2")]


async def test_run_once_skips_redis_when_nothing_expired() -> None:
    repository = FakeRepository()
    redis = FakeRedis()
    worker = _worker(repository, redis)

    expired_count = await worker.run_once()

    assert expired_count == 0
    assert repository.delete_calls == [NOW]
    assert redis.delete_calls == []


async def test_run_once_survives_redis_delete_failure() -> None:
    repository = FakeRepository(expired=("thread-1",))
    redis = FakeRedis(delete_error=RuntimeError("redis down"))
    worker = _worker(repository, redis)

    assert await worker.run_once() == 1


async def test_worker_validates_ttl_interval_and_stops_immediately() -> None:
    repository = FakeRepository()
    redis = FakeRedis()

    with pytest.raises(ValueError, match="TTL"):
        _worker(repository, redis, ttl_seconds=0)
    with pytest.raises(ValueError, match="interval"):
        _worker(repository, redis, interval_seconds=0)

    worker = _worker(repository, redis, interval_seconds=0.01)
    stop = asyncio.Event()
    stop.set()

    await worker.run_forever(stop)
    assert repository.delete_calls == []


async def test_run_forever_continues_after_sweep_error() -> None:
    class FailingRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def delete_expired(self, *, now: datetime) -> tuple[str, ...]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("database down")
            return await super().delete_expired(now=now)

    repository = FailingRepository()
    redis = FakeRedis()
    worker = _worker(repository, redis, interval_seconds=0.01)
    stop = asyncio.Event()

    task = asyncio.create_task(worker.run_forever(stop))
    for _ in range(100):
        if repository.calls >= 2:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await task

    assert repository.calls >= 2


def test_miner_registry_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.once is False
    assert args.interval == DEFAULT_SWEEP_INTERVAL_SECONDS
