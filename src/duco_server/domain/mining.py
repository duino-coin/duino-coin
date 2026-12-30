"""Mining domain: active miner heartbeats, share validation and block generation."""

import hashlib
import secrets
from dataclasses import dataclass
from decimal import Decimal
from ipaddress import ip_address
from math import isfinite
from typing import Final

from duco_server.domain.accounts import InvalidUsernameError, validate_username

MAX_THREAD_ID_LENGTH: Final = 255
MAX_MINER_TEXT_LENGTH: Final = 256
MAX_MINING_TEXT_LENGTH: Final = 128
MAX_JOB_DIFFICULTY: Final = 10_000_000
BLOCK_PROBABILITY: Final = 500_000
BLOCK_REWARD: Final = Decimal("28.11")
DEFAULT_MINING_ALGORITHM: Final = "DUCO-S1"


class InvalidMinerSessionError(ValueError):
    """Miner heartbeat fields do not satisfy the session rules."""


class InvalidMiningJobError(ValueError):
    """Mining job fields are malformed or out of range."""


class InvalidShareError(ValueError):
    """A submitted share value cannot be parsed."""


@dataclass(frozen=True, slots=True)
class MinerHeartbeat:
    """Validated active-miner state persisted to PostgreSQL and cached in Redis."""

    thread_id: str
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

    def __post_init__(self) -> None:
        if (
            not self.thread_id
            or self.thread_id.strip() != self.thread_id
            or len(self.thread_id) > MAX_THREAD_ID_LENGTH
            or _has_control_characters(self.thread_id)
        ):
            raise InvalidMinerSessionError("invalid miner thread id")
        try:
            validate_username(self.username)
        except InvalidUsernameError as exc:
            raise InvalidMinerSessionError("invalid miner username") from exc
        _validate_non_negative_number(self.hashrate, "hashrate")
        if self.sharetime is not None:
            _validate_non_negative_number(self.sharetime, "sharetime")
        _validate_non_negative_int(self.accepted, "accepted")
        _validate_non_negative_int(self.rejected, "rejected")
        if self.diff is not None:
            _validate_non_negative_int(self.diff, "diff")
        if self.threads is not None:
            _validate_non_negative_int(self.threads, "threads")
            if self.threads < 1:
                raise InvalidMinerSessionError("threads must be positive")
        if self.kolkaid is not None:
            _validate_non_negative_int(self.kolkaid, "kolkaid")
        _validate_non_negative_int(self.ping, "ping")
        if self.sharerate is not None:
            _validate_non_negative_int(self.sharerate, "sharerate")
        for name in (
            "software",
            "identifier",
            "algorithm",
            "pool",
            "walletid",
            "iot",
        ):
            value = getattr(self, name)
            if value is not None:
                _validate_optional_text(value, name)
        if self.ip is not None:
            _validate_ip(self.ip)


@dataclass(frozen=True, slots=True)
class MiningJob:
    """DUCO-S1 job challenge sent to a miner."""

    last_block_hash: str
    expected_hash: str
    nonce: int
    difficulty: int

    def __post_init__(self) -> None:
        _validate_single_line(self.last_block_hash, "last block hash")
        _validate_single_line(self.expected_hash, "expected hash")
        _validate_int_range(self.difficulty, "difficulty", minimum=1, maximum=MAX_JOB_DIFFICULTY)
        maximum_nonce = 100 * self.difficulty
        _validate_int_range(self.nonce, "nonce", minimum=0, maximum=maximum_nonce)
        if _expected_hash(self.last_block_hash, self.nonce) != self.expected_hash:
            raise InvalidMiningJobError("expected hash does not match last block hash and nonce")


@dataclass(frozen=True, slots=True)
class ShareValidation:
    """Outcome of validating a submitted share against its job."""

    accepted: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class MiningBlock:
    """Validated block candidate ready to persist in the `blocks` table."""

    hash: str
    finder: str
    amount: Decimal

    def __post_init__(self) -> None:
        _validate_single_line(self.hash, "block hash")
        _validate_single_line(self.finder, "block finder")
        if not self.amount.is_finite() or self.amount < 0:
            raise InvalidMiningJobError("block amount must be finite and non-negative")


def create_mining_job(
    last_block_hash: str,
    difficulty: int,
    *,
    nonce: int | None = None,
) -> MiningJob:
    """Create a DUCO-S1 job with a random nonce in [0, 100 * difficulty]."""
    _validate_single_line(last_block_hash, "last block hash")
    _validate_int_range(difficulty, "difficulty", minimum=1, maximum=MAX_JOB_DIFFICULTY)
    if nonce is None:
        nonce = secrets.randbelow(100 * difficulty + 1)
    else:
        _validate_int_range(nonce, "nonce", minimum=0, maximum=100 * difficulty)
    return MiningJob(
        last_block_hash=last_block_hash,
        expected_hash=_expected_hash(last_block_hash, nonce),
        nonce=nonce,
        difficulty=difficulty,
    )


def parse_share_result(value: str | int) -> int:
    """Parse a miner-submitted share result (decimal, binary `0b...`, or int)."""
    if isinstance(value, bool):
        raise InvalidShareError("share result must be an integer")
    if isinstance(value, int):
        if value < 0:
            raise InvalidShareError("share result must be non-negative")
        return value
    if not isinstance(value, str):
        raise InvalidShareError("share result must be a string or integer")
    text = value.strip()
    if not text:
        raise InvalidShareError("share result must not be empty")
    try:
        parsed = int(text, 2) if text.lower().startswith("0b") else int(text, 10)
    except ValueError as exc:
        raise InvalidShareError("share result is not an integer") from exc
    if parsed < 0:
        raise InvalidShareError("share result must be non-negative")
    return parsed


def validate_share(job: MiningJob, submitted_result: str | int) -> ShareValidation:
    """Validate a miner's nonce result against the job's expected hash."""
    try:
        parsed = parse_share_result(submitted_result)
    except InvalidShareError as exc:
        return ShareValidation(accepted=False, reason=str(exc))
    if parsed != job.nonce:
        return ShareValidation(accepted=False, reason="share result does not match job")
    if _expected_hash(job.last_block_hash, parsed) != job.expected_hash:
        return ShareValidation(accepted=False, reason="share hash does not match job")
    return ShareValidation(accepted=True)


def is_valid_share(job: MiningJob, submitted_result: str | int) -> bool:
    """Return whether the submitted share is valid for the job."""
    return validate_share(job, submitted_result).accepted


def should_generate_block(
    roll: int,
    *,
    probability: int = BLOCK_PROBABILITY,
) -> bool:
    """Return whether a block roll (0..probability inclusive) wins a block."""
    _validate_int_range(probability, "probability", minimum=1)
    _validate_int_range(roll, "roll", minimum=0, maximum=probability)
    return roll == 1


def draw_block_roll(*, probability: int = BLOCK_PROBABILITY) -> int:
    """Draw a cryptographically random block roll in [0, probability]."""
    _validate_int_range(probability, "probability", minimum=1)
    return secrets.randbelow(probability + 1)


def generate_block(
    username: str,
    *,
    reward: Decimal = BLOCK_REWARD,
    block_hash: str | None = None,
    algorithm: str = DEFAULT_MINING_ALGORITHM,
) -> MiningBlock:
    """Build a block for a finder; derive a deterministic-free hash when omitted."""
    try:
        validated_username = validate_username(username)
    except InvalidUsernameError as exc:
        raise InvalidMiningJobError("invalid block finder username") from exc
    if not reward.is_finite() or reward < 0:
        raise InvalidMiningJobError("block reward must be finite and non-negative")
    _validate_single_line(algorithm, "algorithm")
    if block_hash is None:
        random_part = secrets.randbelow(562_201) - 281_100
        digest_input = f"{validated_username}{reward}{random_part}".encode()
        block_hash = hashlib.sha1(digest_input, usedforsecurity=False).hexdigest()
    else:
        _validate_single_line(block_hash, "block hash")
    return MiningBlock(
        hash=block_hash,
        finder=f"{validated_username} ({algorithm})",
        amount=reward,
    )


def _expected_hash(last_block_hash: str, nonce: int) -> str:
    payload = f"{last_block_hash}{nonce}".encode()
    return hashlib.sha1(payload, usedforsecurity=False).hexdigest()


def _validate_single_line(value: str, name: str) -> None:
    if (
        not value
        or value.strip() != value
        or len(value) > MAX_MINING_TEXT_LENGTH
        or _has_control_characters(value)
    ):
        raise InvalidMiningJobError(f"invalid mining {name}")


def _validate_int_range(
    value: int,
    name: str,
    *,
    minimum: int,
    maximum: int | None = None,
) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidMiningJobError(f"mining {name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        raise InvalidMiningJobError(f"mining {name} is out of range")


def _has_control_characters(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _validate_optional_text(value: str, name: str) -> None:
    if (
        not value
        or len(value) > MAX_MINER_TEXT_LENGTH
        or value.strip() != value
        or _has_control_characters(value)
    ):
        raise InvalidMinerSessionError(f"invalid miner {name}")


def _validate_non_negative_number(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidMinerSessionError(f"{name} must be numeric")
    if not isfinite(value) or value < 0:
        raise InvalidMinerSessionError(f"{name} must be finite and non-negative")


def _validate_non_negative_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidMinerSessionError(f"{name} must be an integer")
    if value < 0:
        raise InvalidMinerSessionError(f"{name} must be non-negative")


def _validate_ip(value: str) -> None:
    try:
        ip_address(value)
    except ValueError as exc:
        raise InvalidMinerSessionError("invalid miner ip") from exc
