"""Tests for pool reward and worker settlement."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
import pytest

from duco_server.domain.mining import MinerHeartbeat
from duco_server.domain.pools import PoolRewardBatch
from duco_server.infra.pool_settlement import (
    PoolSettlementError,
    PoolSettlementService,
    parse_reward_batch,
    parse_workers_payload,
)
from duco_server.infra.repos.pools import PoolSettlementTarget
from duco_server.infra.repos.transactions import RewardCreditResult


@dataclass
class FakePools:
    target: PoolSettlementTarget | None = None
    calls: list[str] = field(default_factory=list)

    async def get_settlement_target(self, identifier: str) -> PoolSettlementTarget | None:
        self.calls.append(identifier)
        return self.target

    async def get_pool_name(self, identifier: str) -> str | None:
        if self.target is None or self.target.identifier != identifier:
            return "Pool One"
        return self.target.name


@dataclass
class FakeTransactions:
    result: RewardCreditResult = field(
        default_factory=lambda: RewardCreditResult(credited=0, skipped=0)
    )
    calls: list[tuple[str, PoolRewardBatch]] = field(default_factory=list)

    async def credit_pool_rewards(
        self,
        *,
        pool_id: str,
        pool_name: str,
        batch: PoolRewardBatch,
    ) -> RewardCreditResult:
        del pool_name
        self.calls.append((pool_id, batch))
        return self.result


@dataclass
class FakeRegistry:
    heartbeats: list[MinerHeartbeat] = field(default_factory=list)

    async def touch(
        self,
        heartbeat: MinerHeartbeat,
        *,
        pool_id: str | None = None,
    ) -> object:
        del pool_id
        self.heartbeats.append(heartbeat)
        return None


def _transport(
    *,
    rewards: object = None,
    workers: object = None,
    rewards_status: int = 200,
    workers_status: int = 200,
    seen_urls: list[str] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if seen_urls is not None:
            seen_urls.append(url)
        if "rewards_" in request.url.path:
            if rewards_status != 200:
                return httpx.Response(rewards_status, text="error")
            return httpx.Response(200, json=rewards)
        if "workers_" in request.url.path:
            if workers_status != 200:
                return httpx.Response(workers_status, text="error")
            return httpx.Response(200, json=workers)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def _settle(
    transport: httpx.MockTransport,
    *,
    target: PoolSettlementTarget | None = None,
    transactions: FakeTransactions | None = None,
    registry: FakeRegistry | None = None,
    pool_id: str = "pool-1",
) -> tuple[object, FakePools, FakeTransactions, FakeRegistry]:
    pools = FakePools(
        target=target
        or PoolSettlementTarget(identifier=pool_id, name="Pool One", host="pool.example")
    )
    tx = transactions or FakeTransactions(result=RewardCreditResult(credited=2, skipped=1))
    reg = registry or FakeRegistry()
    async with httpx.AsyncClient(transport=transport, timeout=1.0) as client:
        service = PoolSettlementService(
            pools=pools,  # type: ignore[arg-type]
            transactions=tx,  # type: ignore[arg-type]
            registry=reg,  # type: ignore[arg-type]
            client=client,
        )
        result = await service.settle(pool_id)
    return result, pools, tx, reg


REWARDS_PAYLOAD = {
    "batch_id": "batch-1",
    "entries": [
        {"id": "e1", "username": "alice", "amount": "1.5"},
        {"id": "e2", "username": "bob", "amount": "2.25"},
    ],
}
WORKERS_PAYLOAD: dict[str, Any] = {
    "thread-1": {"username": "alice", "hashrate": 100.0, "accepted": 3},
    "thread-2": {"username": "bob"},
    "thread-bad": {"username": "bad name"},
}


async def test_settles_rewards_and_workers_from_legacy_endpoints() -> None:
    seen_urls: list[str] = []
    transport = _transport(
        rewards=REWARDS_PAYLOAD,
        workers=WORKERS_PAYLOAD,
        seen_urls=seen_urls,
    )

    result, pools, transactions, registry = await _settle(transport)

    assert result is not None
    assert result.batch_id == "batch-1"  # type: ignore[attr-defined]
    assert result.credited == 2  # type: ignore[attr-defined]
    assert result.skipped == 1  # type: ignore[attr-defined]
    assert result.workers_settled == 2  # type: ignore[attr-defined]
    assert result.workers_skipped == 1  # type: ignore[attr-defined]
    assert pools.calls == ["pool-1"]
    assert len(transactions.calls) == 1
    pool_id, batch = transactions.calls[0]
    assert pool_id == "pool-1"
    assert batch.batch_id == "batch-1"
    assert [(entry.entry_id, entry.username, entry.amount) for entry in batch.entries] == [
        ("e1", "alice", Decimal("1.5")),
        ("e2", "bob", Decimal("2.25")),
    ]
    assert [heartbeat.thread_id for heartbeat in registry.heartbeats] == [
        "thread-1",
        "thread-2",
    ]
    assert registry.heartbeats[0].hashrate == 100.0
    assert seen_urls == [
        "http://pool.example/rewards_Pool%20One.json",
        "http://pool.example/workers_Pool%20One.json",
    ]


async def test_settlement_invalidates_credited_balance_cache() -> None:
    class Balances:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def invalidate(self, username: str) -> None:
            self.calls.append(username)

    balances = Balances()
    async with httpx.AsyncClient(
        transport=_transport(rewards=REWARDS_PAYLOAD), timeout=1.0
    ) as client:
        service = PoolSettlementService(
            pools=FakePools(  # type: ignore[arg-type]
                target=PoolSettlementTarget(
                    identifier="pool-1", name="Pool One", host="pool.example"
                )
            ),
            transactions=FakeTransactions(result=RewardCreditResult(credited=2, skipped=0)),  # type: ignore[arg-type]
            registry=FakeRegistry(),  # type: ignore[arg-type]
            client=client,
            balances=balances,  # type: ignore[arg-type]
        )
        await service.settle("pool-1")

    assert sorted(balances.calls) == ["alice", "bob"]


async def test_settle_uploaded_handles_legacy_reward_map_and_short_workers() -> None:
    transactions = FakeTransactions(result=RewardCreditResult(credited=1, skipped=0))
    registry = FakeRegistry()
    async with httpx.AsyncClient(
        transport=_transport(rewards={}),
        timeout=1.0,
    ) as client:
        service = PoolSettlementService(
            pools=FakePools(),  # type: ignore[arg-type]
            transactions=transactions,  # type: ignore[arg-type]
            registry=registry,  # type: ignore[arg-type]
            client=client,
        )
        result = await service.settle_uploaded(
            "pool-1",
            rewards_payload={"alice": 1.5},
            batch_id="legacy-batch-1",
            workers_payload={
                "0000000000000001": {
                    "u": "alice",
                    "h": 50.0,
                    "a": 2,
                    "r": 0,
                    "d": 5,
                    "sft": "miner",
                    "al": "DUCO-S1",
                    "p": "rs-node-1",
                    "ip": "127.0.0.1",
                }
            },
        )

    assert result.credited == 1
    assert result.workers_settled == 1
    pool_id, batch = transactions.calls[0]
    assert pool_id == "pool-1"
    assert [(entry.username, entry.amount) for entry in batch.entries] == [
        ("alice", Decimal("1.5"))
    ]
    assert [heartbeat.thread_id for heartbeat in registry.heartbeats] == ["0000000000000001"]
    assert registry.heartbeats[0].username == "alice"
    assert registry.heartbeats[0].algorithm == "DUCO-S1"
    assert registry.heartbeats[0].pool == "rs-node-1"


async def test_missing_target_returns_none_without_http() -> None:
    pools = FakePools(target=None)
    transactions = FakeTransactions()
    seen_urls: list[str] = []
    async with httpx.AsyncClient(
        transport=_transport(rewards=REWARDS_PAYLOAD, seen_urls=seen_urls),
        timeout=1.0,
    ) as client:
        service = PoolSettlementService(
            pools=pools,  # type: ignore[arg-type]
            transactions=transactions,  # type: ignore[arg-type]
            registry=FakeRegistry(),  # type: ignore[arg-type]
            client=client,
        )
        result = await service.settle("missing")

    assert result is None
    assert pools.calls == ["missing"]
    assert transactions.calls == []
    assert seen_urls == []


async def test_rewards_failure_raises_and_does_not_credit() -> None:
    transactions = FakeTransactions()
    with pytest.raises(PoolSettlementError, match="failed to fetch"):
        await _settle(
            _transport(rewards_status=500),
            transactions=transactions,
        )
    assert transactions.calls == []


async def test_invalid_rewards_payload_raises() -> None:
    with pytest.raises(PoolSettlementError, match="invalid rewards payload"):
        await _settle(_transport(rewards={"batch_id": "b1", "entries": "bad"}))


async def test_workers_failure_is_logged_but_rewards_still_settle() -> None:
    result, _, transactions, registry = await _settle(
        _transport(rewards=REWARDS_PAYLOAD, workers_status=404),
        transactions=FakeTransactions(result=RewardCreditResult(credited=2, skipped=0)),
    )

    assert result is not None
    assert result.credited == 2  # type: ignore[attr-defined]
    assert result.workers_settled == 0  # type: ignore[attr-defined]
    assert len(transactions.calls) == 1
    assert registry.heartbeats == []


async def test_http_scheme_host_is_not_doubled() -> None:
    seen_urls: list[str] = []
    target = PoolSettlementTarget(
        identifier="pool-1",
        name="Pool One",
        host="https://pool.example",
    )
    await _settle(
        _transport(rewards=REWARDS_PAYLOAD, workers={}, seen_urls=seen_urls),
        target=target,
    )

    assert seen_urls == [
        "https://pool.example/rewards_Pool%20One.json",
        "https://pool.example/workers_Pool%20One.json",
    ]


async def test_migrated_pool_settlement_requires_https() -> None:
    http_target = PoolSettlementTarget(
        identifier="pool-1",
        name="Pool One",
        host="http://pool.example",
        migrated=True,
    )
    with pytest.raises(PoolSettlementError, match="https"):
        await _settle(
            _transport(rewards=REWARDS_PAYLOAD),
            target=http_target,
        )

    seen_urls: list[str] = []
    https_default = PoolSettlementTarget(
        identifier="pool-1",
        name="Pool One",
        host="pool.example",
        migrated=True,
    )
    await _settle(
        _transport(rewards=REWARDS_PAYLOAD, workers={}, seen_urls=seen_urls),
        target=https_default,
    )
    assert seen_urls[0] == "https://pool.example/rewards_Pool%20One.json"


def test_parse_reward_batch_rejects_invalid_batches_and_skips_bad_entries() -> None:
    batch = parse_reward_batch(REWARDS_PAYLOAD)
    assert batch.batch_id == "batch-1"
    assert len(batch.entries) == 2
    assert batch.skipped == 0

    mixed = parse_reward_batch(
        {
            "batch_id": "b1",
            "entries": [
                {"id": "e1", "username": "bad name", "amount": "1"},
                {"id": "e2", "username": "alice", "amount": "-1"},
                {"id": "e3", "username": "bob", "amount": "2"},
                {"id": "e3", "username": "carol", "amount": "3"},
            ],
        }
    )
    assert [entry.username for entry in mixed.entries] == ["bob"]
    assert mixed.skipped == 3

    bad_payloads: list[object] = [
        {"batch_id": "bad batch", "entries": []},
        {"batch_id": "b1", "entries": [], "extra": True},
    ]
    for bad in bad_payloads:
        with pytest.raises(PoolSettlementError, match="invalid reward"):
            parse_reward_batch(bad)


def test_parse_workers_supports_list_and_mapping() -> None:
    mapping = parse_workers_payload(WORKERS_PAYLOAD)
    assert [heartbeat.thread_id for heartbeat in mapping.heartbeats] == [
        "thread-1",
        "thread-2",
    ]
    assert mapping.skipped == 1

    listed = parse_workers_payload(
        [
            {"thread_id": "thread-1", "username": "alice"},
            {"threadid": "thread-2", "username": "bob"},
            "not-a-worker",
        ]
    )
    assert [heartbeat.thread_id for heartbeat in listed.heartbeats] == [
        "thread-1",
        "thread-2",
    ]
    assert listed.skipped == 1

    with pytest.raises(PoolSettlementError, match="workers payload"):
        parse_workers_payload("bad")
