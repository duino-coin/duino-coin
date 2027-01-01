"""Tests for the duco-pools-rs HTTP compatibility endpoints."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from duco_server.gateway.health import HttpRequest
from duco_server.gateway.pool_http import PoolSyncHttpHandler
from duco_server.infra.pool_settlement import (
    PoolSettlementError,
    PoolSettlementResult,
    parse_reward_batch,
    parse_workers_payload,
)
from duco_server.infra.repos.pools import PoolSettlementTarget


@dataclass
class FakePools:
    target: PoolSettlementTarget | None = None
    login_result: bool = True
    sync_result: bool = True
    login_calls: list[dict[str, object]] = field(default_factory=list)
    sync_calls: list[dict[str, object]] = field(default_factory=list)

    async def get_settlement_target(self, identifier: str) -> PoolSettlementTarget | None:
        if self.target is None or self.target.identifier != identifier:
            return None
        return self.target

    async def login_pool(self, *, identifier: str, host: str, port: int) -> bool:
        self.login_calls.append({"identifier": identifier, "host": host, "port": port})
        return self.login_result

    async def record_sync(
        self,
        *,
        identifier: str,
        cpu: float,
        ram: float,
        connections: int,
        block_increase: int,
    ) -> bool:
        self.sync_calls.append(
            {
                "identifier": identifier,
                "cpu": cpu,
                "ram": ram,
                "connections": connections,
                "block_increase": block_increase,
            }
        )
        return self.sync_result


@dataclass
class FakeSettlement:
    result: PoolSettlementResult = field(
        default_factory=lambda: PoolSettlementResult(
            batch_id="batch",
            credited=1,
            skipped=0,
            workers_settled=1,
            workers_skipped=0,
        )
    )
    calls: list[tuple[str, object, object]] = field(default_factory=list)

    async def settle_uploaded(
        self,
        pool_id: str,
        *,
        rewards_payload: object,
        workers_payload: object | None = None,
        batch_id: str | None = None,
    ) -> PoolSettlementResult:
        del batch_id
        self.calls.append((pool_id, rewards_payload, workers_payload))
        return self.result


@dataclass
class FakeUsers:
    banned: tuple[str, ...] = ("eve", "mallory")

    async def list_banned_usernames(self) -> tuple[str, ...]:
        return self.banned


def _handler(
    *,
    pools: FakePools | None = None,
    settlement: FakeSettlement | None = None,
    curve_file: Path | None = None,
) -> tuple[PoolSyncHttpHandler, FakePools, FakeSettlement]:
    pool_repo = pools or FakePools(
        target=PoolSettlementTarget(
            identifier="rsnode",
            name="rs-node-1",
            host="127.0.0.1",
        )
    )
    settlement_service = settlement or FakeSettlement()
    handler = PoolSyncHttpHandler(
        pools=pool_repo,  # type: ignore[arg-type]
        settlement=settlement_service,  # type: ignore[arg-type]
        users=FakeUsers(),  # type: ignore[arg-type]
        curve_file=curve_file,
    )
    return handler, pool_repo, settlement_service


def _multipart_body(rewards: bytes, workers: bytes) -> tuple[str, bytes]:
    boundary = "----ducotest"
    parts = []
    for name, filename, payload in (
        ("rewards", "rewards_rs-node-1.json", rewards),
        ("workers", "workers_rs-node-1.json", workers),
    ):
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                "Content-Type: application/json\r\n\r\n"
            ).encode("latin-1")
            + payload
            + b"\r\n"
        )
    body = b"".join(parts) + f"--{boundary}--\r\n".encode("latin-1")
    return f"multipart/form-data; boundary={boundary}", body


def _sync_request(
    *,
    method: str = "POST",
    query: dict[str, str] | None = None,
    body: bytes = b"",
    content_type: str = "",
) -> HttpRequest:
    return HttpRequest(
        method=method,
        path="/pool_sync/",
        query={
            "host": "127.0.0.1",
            "port": "6000",
            "version": "0.3",
            "identifier": "rsnode",
            "name": "rs-node-1",
            "blockIncrease": "3",
            "cpu": "12.5",
            "ram": "40.0",
            "connections": "7",
            **(query or {}),
        },
        headers={"content-type": content_type},
        body=body,
    )


async def test_pool_sync_http_accepts_duco_pools_rs_multipart_upload() -> None:
    handler, pools, settlement = _handler()
    rewards = {"alice": 1.5}
    workers = {
        "0000000000000001": {
            "u": "alice",
            "h": 120.0,
            "s": 0.5,
            "a": 3,
            "r": 1,
            "d": 5,
            "sft": "duco-miner",
            "id": "rig-1",
            "wd": "wallet",
            "k": "chip-1",
            "pg": 20.5,
            "it": "temp",
            "ip": "127.0.0.1",
            "c": 1,
            "al": "DUCO-S1",
            "p": "rs-node-1",
        }
    }
    content_type, body = _multipart_body(
        json.dumps(rewards).encode(),
        json.dumps(workers).encode(),
    )

    response = await handler(_sync_request(body=body, content_type=content_type))

    assert response is not None
    assert response.status == 200
    payload = json.loads(response.body)
    assert payload["success"] is True
    assert payload["message"] == "SyncOK"
    assert pools.login_calls == [{"identifier": "rsnode", "host": "127.0.0.1", "port": 6000}]
    assert pools.sync_calls == [
        {
            "identifier": "rsnode",
            "cpu": 12.5,
            "ram": 40.0,
            "connections": 7,
            "block_increase": 3,
        }
    ]
    assert len(settlement.calls) == 1
    pool_id, rewards_payload, workers_payload = settlement.calls[0]
    assert pool_id == "rsnode"
    assert rewards_payload == rewards
    assert workers_payload == workers


async def test_migrated_pool_http_requires_secret_signed_rewards_and_unused_nonce() -> None:
    import hashlib
    import hmac

    from duco_server.domain.pools import hash_pool_secret
    from duco_server.infra.repos.pools import PoolAuthRecord

    secret = "migrated-pool-secret-0123456789abcd"
    used_nonces: set[str] = set()

    @dataclass
    class MigratedPools(FakePools):
        async def get_pool_auth(self, identifier: str) -> PoolAuthRecord | None:
            if identifier != "rsnode":
                return None
            return PoolAuthRecord(secret_hash=hash_pool_secret(secret))

        async def consume_settlement_nonce(self, pool_identifier: str, nonce: str) -> bool:
            del pool_identifier
            if nonce in used_nonces:
                return False
            used_nonces.add(nonce)
            return True

        async def release_settlement_nonce(self, pool_identifier: str, nonce: str) -> None:
            del pool_identifier
            used_nonces.discard(nonce)

    pool_repo = MigratedPools(
        target=PoolSettlementTarget(identifier="rsnode", name="rs-node-1", host="127.0.0.1")
    )
    settlement = FakeSettlement()
    handler = PoolSyncHttpHandler(
        pools=pool_repo,  # type: ignore[arg-type]
        settlement=settlement,  # type: ignore[arg-type]
        users=FakeUsers(),  # type: ignore[arg-type]
    )
    rewards = json.dumps(
        {
            "batch_id": "batch-1",
            "entries": [{"id": "e1", "username": "alice", "amount": "1"}],
        }
    ).encode()
    content_type, body = _multipart_body(rewards, b"{}")
    request = _sync_request(
        body=body,
        content_type=content_type,
        query={"batch_id": "batch-1"},
    )
    unsigned = await handler(request)
    assert unsigned is not None
    assert json.loads(unsigned.body)["success"] is False
    assert settlement.calls == []

    from duco_server.gateway.pool_http import _settlement_signature_message

    nonce = "nonce-12345678"
    message = _settlement_signature_message(
        "POST",
        "rsnode",
        "batch-1",
        nonce,
        request.query,
        rewards,
        b"{}",
    )
    signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    signed = HttpRequest(
        method="POST",
        path="/pool_sync/",
        query={**request.query, "host": "127.0.0.1"},
        headers={
            "content-type": content_type,
            "x-pool-secret": secret,
            "x-pool-nonce": nonce,
            "x-pool-signature": signature,
        },
        body=body,
    )
    ok = await handler(signed)
    assert ok is not None
    assert json.loads(ok.body)["success"] is True
    assert len(settlement.calls) == 1

    replay = await handler(signed)
    assert replay is not None
    assert json.loads(replay.body)["success"] is False
    assert len(settlement.calls) == 1

    get_query = {
        "identifier": "rsnode",
        "name": "rs-node-1",
        "port": "6000",
        "blockIncrease": "3",
        "cpu": "12.5",
        "ram": "40.0",
        "connections": "7",
    }
    get_nonce = "get-nonce-12345"
    get_message = _settlement_signature_message(
        "GET",
        "rsnode",
        "",
        get_nonce,
        get_query,
        b"",
        None,
    )
    get_signature = hmac.new(secret.encode(), get_message, hashlib.sha256).hexdigest()
    unsigned_get = await handler(
        HttpRequest(
            method="GET",
            path="/pool_sync/",
            query=get_query,
            headers={"x-pool-secret": secret},
            body=b"",
        )
    )
    assert unsigned_get is not None
    assert json.loads(unsigned_get.body)["success"] is False
    signed_get = await handler(
        HttpRequest(
            method="GET",
            path="/pool_sync/",
            query=get_query,
            headers={
                "x-pool-secret": secret,
                "x-pool-nonce": get_nonce,
                "x-pool-signature": get_signature,
            },
            body=b"",
        )
    )
    assert signed_get is not None
    assert json.loads(signed_get.body)["success"] is True


async def test_pool_sync_http_get_records_telemetry_without_settlement() -> None:
    handler, pools, settlement = _handler()

    response = await handler(_sync_request(method="GET"))

    assert response is not None
    assert json.loads(response.body)["success"] is True
    assert pools.login_calls[0]["port"] == 6000
    assert len(pools.sync_calls) == 1
    assert settlement.calls == []


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ({"identifier": ""}, "No pool ID"),
        ({"name": ""}, "No pool name"),
        ({"name": "wrong"}, "Invalid name"),
        ({"port": "not-a-port"}, "Invalid data"),
        ({"blockIncrease": "-1"}, "Invalid data"),
    ],
)
async def test_pool_sync_http_rejects_invalid_requests_when_matching(
    query: dict[str, str],
    message: str,
) -> None:
    handler, _, _ = _handler()

    response = await handler(_sync_request(method="GET", query=query))

    assert response is not None
    payload = json.loads(response.body)
    assert payload["success"] is False
    assert message in payload["message"]


async def test_pool_sync_http_requires_existing_pool_and_files() -> None:
    handler, _, settlement = _handler(
        pools=FakePools(
            target=PoolSettlementTarget(
                identifier="rsnode",
                name="other-name",
                host="127.0.0.1",
            )
        )
    )
    response = await handler(_sync_request(method="GET"))
    assert response is not None
    assert json.loads(response.body)["success"] is False

    handler, _, _ = _handler()
    response = await handler(
        _sync_request(
            body=b"",
            content_type="multipart/form-data; boundary=missing",
        )
    )
    assert response is not None
    payload = json.loads(response.body)
    assert payload["success"] is False
    assert "missing rewards" in payload["message"]
    assert settlement.calls == []


async def test_poolsyncdata_curve_and_bans_endpoints(tmp_path: Path) -> None:
    curve = tmp_path / "curve.json"
    curve.write_text('{"pc_base": 3.12}', encoding="utf-8")
    handler, _, _ = _handler(curve_file=curve)

    curve_response = await handler(
        HttpRequest(method="GET", path="/poolsyncdata/curve.json", query={}, headers={}, body=b"")
    )
    bans_response = await handler(
        HttpRequest(method="GET", path="/poolsyncdata/bans.json", query={}, headers={}, body=b"")
    )
    missing_response = await handler(
        HttpRequest(method="GET", path="/poolsyncdata/other", query={}, headers={}, body=b"")
    )

    assert curve_response is not None
    assert json.loads(curve_response.body) == {"pc_base": 3.12}
    assert bans_response is not None
    assert json.loads(bans_response.body) == ["eve", "mallory"]
    assert missing_response is None

    missing_handler, _, _ = _handler(curve_file=tmp_path / "missing.json")
    not_found = await missing_handler(
        HttpRequest(method="GET", path="/poolsyncdata/curve.json", query={}, headers={}, body=b"")
    )
    assert not_found is not None
    assert not_found.status == 404


def test_parse_legacy_rewards_map_and_worker_short_keys() -> None:
    with pytest.raises(PoolSettlementError, match="requires an explicit batch_id"):
        parse_reward_batch({"alice": 1.5, "bob": 0})

    batch = parse_reward_batch({"alice": 1.5, "bob": 0}, batch_id="legacy-1")
    assert batch.batch_id == "legacy-1"
    assert len(batch.entries) == 1
    assert batch.entries[0].entry_id == "alice"
    assert batch.entries[0].username == "alice"
    assert batch.entries[0].amount == Decimal("1.5")

    skipped = parse_reward_batch(
        {"alice": "NaN", "bob": True, "bad name": 1.0, "carol": 2.0},
        batch_id="legacy-2",
    )
    assert [entry.username for entry in skipped.entries] == ["carol"]
    assert skipped.skipped == 3

    parsed = parse_workers_payload(
        {
            "0000000000000001": {
                "u": "alice",
                "h": 120.0,
                "s": 0.5,
                "a": 3,
                "r": 1,
                "d": 5,
                "sft": "duco-miner",
                "id": "rig-1",
                "wd": "wallet",
                "k": "chip-1",
                "pg": 20.5,
                "it": "temp",
                "ip": "127.0.0.1",
                "c": 1,
                "al": "DUCO-S1",
                "p": "rs-node-1",
            }
        }
    )
    assert parsed.skipped == 0
    heartbeat = parsed.heartbeats[0]
    assert heartbeat.thread_id == "0000000000000001"
    assert heartbeat.username == "alice"
    assert heartbeat.hashrate == 120.0
    assert heartbeat.accepted == 3
    assert heartbeat.rejected == 1
    assert heartbeat.diff == 5
    assert heartbeat.software == "duco-miner"
    assert heartbeat.identifier == "rig-1"
    assert heartbeat.walletid == "wallet"
    assert heartbeat.kolkaid is None
    assert heartbeat.ping == 20
    assert heartbeat.iot == "temp"
    assert heartbeat.ip == "127.0.0.1"
    assert heartbeat.threads == 1
    assert heartbeat.algorithm == "DUCO-S1"
    assert heartbeat.pool == "rs-node-1"
