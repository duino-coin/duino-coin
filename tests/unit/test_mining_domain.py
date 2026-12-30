"""Tests for mining domain validation, share checks and block generation."""

import hashlib
from dataclasses import replace
from decimal import Decimal

import pytest

from duco_server.domain.mining import (
    BLOCK_REWARD,
    InvalidMinerSessionError,
    InvalidMiningJobError,
    InvalidShareError,
    MinerHeartbeat,
    MiningJob,
    create_mining_job,
    draw_block_roll,
    generate_block,
    is_valid_share,
    parse_share_result,
    should_generate_block,
    validate_share,
)


def test_miner_heartbeat_defaults() -> None:
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice")

    assert heartbeat.hashrate == 0.0
    assert heartbeat.accepted == 0
    assert heartbeat.rejected == 0
    assert heartbeat.ping == 0
    assert heartbeat.ip is None


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("thread_id", ""),
        ("thread_id", " thread-1 "),
        ("thread_id", "bad\nthread"),
        ("thread_id", "x" * 256),
        ("username", "bad name"),
        ("hashrate", -1),
        ("hashrate", float("nan")),
        ("hashrate", float("inf")),
        ("sharetime", -0.1),
        ("accepted", -1),
        ("rejected", True),
        ("diff", -1),
        ("threads", 0),
        ("kolkaid", -1),
        ("ping", -1),
        ("sharerate", -1),
        ("software", ""),
        ("software", "bad\nsoftware"),
        ("software", "x" * 257),
        ("ip", "not-an-ip"),
    ],
)
def test_miner_heartbeat_rejects_invalid_fields(field_name: str, value: object) -> None:
    valid = MinerHeartbeat(thread_id="thread-1", username="alice")

    with pytest.raises(InvalidMinerSessionError):
        replace(valid, **{field_name: value})


def test_miner_heartbeat_accepts_ipv6() -> None:
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice", ip="2001:db8::1")

    assert heartbeat.ip == "2001:db8::1"


def test_create_mining_job_hashes_last_block_and_nonce() -> None:
    job = create_mining_job("block-hash", 2, nonce=45)

    expected = hashlib.sha1(b"block-hash45", usedforsecurity=False).hexdigest()
    assert job == MiningJob(
        last_block_hash="block-hash",
        expected_hash=expected,
        nonce=45,
        difficulty=2,
    )


def test_create_mining_job_random_nonce_within_legacy_range() -> None:
    job = create_mining_job("block-hash", 3)

    assert 0 <= job.nonce <= 300
    assert (
        job.expected_hash
        == hashlib.sha1(
            f"block-hash{job.nonce}".encode(),
            usedforsecurity=False,
        ).hexdigest()
    )


@pytest.mark.parametrize(
    ("last_block_hash", "difficulty", "nonce", "match"),
    [
        ("", 1, 0, "last block hash"),
        ("bad\nhash", 1, 0, "last block hash"),
        ("x" * 129, 1, 0, "last block hash"),
        ("block-hash", 0, 0, "difficulty"),
        ("block-hash", 10_000_001, 0, "difficulty"),
        ("block-hash", True, 0, "difficulty"),
        ("block-hash", 1, -1, "nonce"),
        ("block-hash", 1, 101, "nonce"),
        ("block-hash", 1, True, "nonce"),
    ],
)
def test_create_mining_job_rejects_invalid_fields(
    last_block_hash: str,
    difficulty: int,
    nonce: int,
    match: str,
) -> None:
    with pytest.raises(InvalidMiningJobError, match=match):
        create_mining_job(last_block_hash, difficulty, nonce=nonce)


def test_mining_job_rejects_mismatched_expected_hash() -> None:
    with pytest.raises(InvalidMiningJobError, match="expected hash"):
        MiningJob(
            last_block_hash="block-hash",
            expected_hash="0" * 40,
            nonce=1,
            difficulty=1,
        )


def test_validate_share_accepts_decimal_int_and_binary_results() -> None:
    job = create_mining_job("block-hash", 1, nonce=45)

    assert validate_share(job, "45").accepted is True
    assert validate_share(job, 45).accepted is True
    assert validate_share(job, "0b101101").accepted is True
    assert is_valid_share(job, " 45 ") is True


@pytest.mark.parametrize(
    ("submitted", "match"),
    [
        ("46", "does not match job"),
        (0, "does not match job"),
        ("", "not be empty"),
        ("abc", "not an integer"),
        ("-1", "non-negative"),
        (True, "must be an integer"),
    ],
)
def test_validate_share_rejects_wrong_or_malformed_results(
    submitted: object,
    match: str,
) -> None:
    job = create_mining_job("block-hash", 1, nonce=45)

    result = validate_share(job, submitted)  # type: ignore[arg-type]

    assert result.accepted is False
    assert result.reason is not None
    assert match in result.reason


def test_parse_share_result_validation() -> None:
    assert parse_share_result("0") == 0
    assert parse_share_result("0b101") == 5
    assert parse_share_result(12) == 12
    with pytest.raises(InvalidShareError, match="integer"):
        parse_share_result(1.5)  # type: ignore[arg-type]
    with pytest.raises(InvalidShareError, match="non-negative"):
        parse_share_result(-3)


def test_block_roll_and_probability_checks() -> None:
    assert should_generate_block(1) is True
    assert should_generate_block(0) is False
    assert should_generate_block(2) is False

    roll = draw_block_roll(probability=5)
    assert 0 <= roll <= 5

    with pytest.raises(InvalidMiningJobError, match="roll"):
        should_generate_block(6, probability=5)
    with pytest.raises(InvalidMiningJobError, match="roll"):
        should_generate_block(-1, probability=5)
    with pytest.raises(InvalidMiningJobError, match="probability"):
        should_generate_block(1, probability=0)


def test_generate_block_builds_legacy_finder_and_hash() -> None:
    block = generate_block("alice")

    assert block.finder == "alice (DUCO-S1)"
    assert block.amount == BLOCK_REWARD
    assert len(block.hash) == 40
    assert all(char in "0123456789abcdef" for char in block.hash)

    explicit = generate_block(
        "alice",
        reward=Decimal("12.5"),
        block_hash="block-hash",
        algorithm="XXHASH",
    )
    assert explicit.hash == "block-hash"
    assert explicit.finder == "alice (XXHASH)"
    assert explicit.amount == Decimal("12.5")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"username": "bad name"}, "username"),
        ({"username": "alice", "reward": Decimal("-1")}, "reward"),
        ({"username": "alice", "reward": Decimal("NaN")}, "reward"),
        ({"username": "alice", "algorithm": ""}, "algorithm"),
        ({"username": "alice", "block_hash": "bad\nhash"}, "block hash"),
    ],
)
def test_generate_block_rejects_invalid_values(
    kwargs: dict[str, object],
    match: str,
) -> None:
    with pytest.raises(InvalidMiningJobError, match=match):
        generate_block(**kwargs)  # type: ignore[arg-type]
