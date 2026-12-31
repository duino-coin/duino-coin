"""Tests for pool registration, reward batches and validation."""

from decimal import Decimal

import pytest

from duco_server.domain.pools import (
    InvalidPoolHostError,
    InvalidPoolIdentifierError,
    InvalidPoolNameError,
    InvalidPoolPortError,
    InvalidRewardBatchError,
    PoolRegistrationRequest,
    PoolRewardBatch,
    PoolRewardEntry,
    build_pool_registration_request,
    canonical_pool_payload,
    reward_idempotency_key,
    sign_pool_payload,
    validate_pool_identifier,
    verify_pool_signature,
)


def test_validate_pool_identifier_accepts_valid_values() -> None:
    assert validate_pool_identifier("pool-1") == "pool-1"
    assert validate_pool_identifier("Pool_01.test") == "Pool_01.test"


@pytest.mark.parametrize("identifier", ["", "bad id", "bad/id", "a" * 65, "pool\n"])
def test_validate_pool_identifier_rejects_invalid_values(identifier: str) -> None:
    with pytest.raises(InvalidPoolIdentifierError, match="identifier"):
        validate_pool_identifier(identifier)


def test_build_pool_registration_request_normalizes_fields() -> None:
    request = build_pool_registration_request(
        identifier="pool-1",
        name="  Pool One  ",
        host="  pool.example  ",
        port=2811,
        hidden=True,
    )

    assert request == PoolRegistrationRequest(
        identifier="pool-1",
        name="Pool One",
        host="pool.example",
        port=2811,
        hidden=True,
    )


@pytest.mark.parametrize(
    ("kwargs", "error_type"),
    [
        ({"identifier": "bad id"}, InvalidPoolIdentifierError),
        ({"name": "   "}, InvalidPoolNameError),
        ({"name": "a" * 129}, InvalidPoolNameError),
        ({"name": "bad\nname"}, InvalidPoolNameError),
        ({"host": ""}, InvalidPoolHostError),
        ({"host": "bad host"}, InvalidPoolHostError),
        ({"host": "a" * 256}, InvalidPoolHostError),
        ({"port": 0}, InvalidPoolPortError),
        ({"port": 65536}, InvalidPoolPortError),
        ({"port": True}, InvalidPoolPortError),
    ],
)
def test_build_pool_registration_request_rejects_invalid_fields(
    kwargs: dict[str, object],
    error_type: type[ValueError],
) -> None:
    values: dict[str, object] = {
        "identifier": "pool-1",
        "name": "Pool One",
        "host": "pool.example",
        "port": 2811,
    }
    values.update(kwargs)

    with pytest.raises(error_type):
        build_pool_registration_request(**values)  # type: ignore[arg-type]


def test_reward_batch_and_idempotency_key_validation() -> None:
    entry = PoolRewardEntry(entry_id="e1", username="alice", amount=Decimal("1.5"))
    batch = PoolRewardBatch(batch_id="batch-1", entries=(entry,))

    assert batch.entries == (entry,)
    assert reward_idempotency_key("pool-1", "batch-1", "e1") == "pool-1:batch-1:e1"

    with pytest.raises(InvalidRewardBatchError, match="entry id"):
        PoolRewardEntry(entry_id="bad id", username="alice", amount=Decimal("1"))
    with pytest.raises(InvalidRewardBatchError, match="username"):
        PoolRewardEntry(entry_id="e1", username="bad name", amount=Decimal("1"))
    with pytest.raises(InvalidRewardBatchError, match="amount"):
        PoolRewardEntry(entry_id="e1", username="alice", amount=Decimal("0"))
    with pytest.raises(InvalidRewardBatchError, match="amount"):
        PoolRewardEntry(entry_id="e1", username="alice", amount=Decimal("NaN"))
    with pytest.raises(InvalidRewardBatchError, match="batch id"):
        PoolRewardBatch(batch_id="bad batch", entries=())
    with pytest.raises(InvalidRewardBatchError, match="duplicate"):
        PoolRewardBatch(batch_id="batch-1", entries=(entry, entry))
    with pytest.raises(InvalidRewardBatchError, match="entry id"):
        reward_idempotency_key("pool-1", "batch-1", "bad id")
    with pytest.raises(InvalidPoolIdentifierError, match="identifier"):
        reward_idempotency_key("bad id", "batch-1", "e1")


def test_pool_payload_signature_is_canonical_and_constant_time_verified() -> None:
    payload = {"identifier": "pool-1", "blocks": {"blockIncrease": 2}, "cpu": 1.5}
    signature = sign_pool_payload(payload, "secret")

    assert len(signature) == 64
    assert canonical_pool_payload(payload) == (
        b'{"blocks":{"blockIncrease":2},"cpu":1.5,"identifier":"pool-1"}'
    )
    assert canonical_pool_payload({**payload, "signature": "ignored"}) == (
        canonical_pool_payload(payload)
    )
    assert verify_pool_signature(payload, signature, "secret") is True
    assert verify_pool_signature(payload, signature.upper(), "secret") is False
    assert verify_pool_signature(payload, None, "secret") is False
    assert verify_pool_signature({**payload, "cpu": 9.9}, signature, "secret") is False
    assert verify_pool_signature(payload, signature, "other") is False
    with pytest.raises(ValueError, match="secret"):
        sign_pool_payload(payload, "")
