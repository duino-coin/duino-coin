"""Pools domain: registration validation, sync, rewards and payload rules."""

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from duco_server.domain.accounts import InvalidUsernameError, validate_username

POOL_IDENTIFIER_PATTERN: Final = r"^[A-Za-z0-9_.-]{1,64}$"
# Hostnames/IPs with an optional http(s) scheme, but no path, query or userinfo.
POOL_HOST_PATTERN: Final = r"^(?:https?://)?[A-Za-z0-9._:-]{1,255}$"
POOL_BATCH_COMPONENT_PATTERN: Final = r"^[A-Za-z0-9_.-]{1,128}$"
MAX_POOL_NAME_LENGTH: Final = 128
MIN_POOL_PORT: Final = 1
MAX_POOL_PORT: Final = 65535

_IDENTIFIER_RE: Final = re.compile(POOL_IDENTIFIER_PATTERN)
_HOST_RE: Final = re.compile(POOL_HOST_PATTERN)
_BATCH_COMPONENT_RE: Final = re.compile(POOL_BATCH_COMPONENT_PATTERN)


class InvalidPoolIdentifierError(ValueError):
    """Pool identifier is malformed."""


class InvalidPoolNameError(ValueError):
    """Pool name is empty, too long or contains control characters."""


class InvalidPoolHostError(ValueError):
    """Pool host is malformed or too long."""


class InvalidPoolPortError(ValueError):
    """Pool port is outside the valid TCP range."""


class InvalidRewardBatchError(ValueError):
    """Pool reward batch or entry is malformed."""


POOL_SIGNATURE_PATTERN: Final = r"^[0-9a-fA-F]{64}$"
POOL_SECRET_PATTERN: Final = r"^[A-Za-z0-9_.~-]{32,256}$"  # noqa: S105
MAX_REWARD_AMOUNT: Final = Decimal("1000")
MAX_REWARD_BATCH_TOTAL: Final = Decimal("100000")
MAX_POOL_DAILY_REWARD: Final = Decimal("100000")
MAX_REWARD_BATCH_ENTRIES: Final = 10_000
MAX_WORKERS_PER_PAYLOAD: Final = 10_000


class PoolRewardCapError(RuntimeError):
    """Pool exceeded the daily reward cap."""


class PoolDisabledError(RuntimeError):
    """Pool is disabled or missing during settlement."""


def generate_pool_secret() -> str:
    """Create a high-entropy pool secret to hand to a pool once."""
    return secrets.token_urlsafe(32)


def hash_pool_secret(secret: str) -> str:
    """Hash a pool secret with a random per-secret salt for storage."""
    if not re.fullmatch(POOL_SECRET_PATTERN, secret):
        raise ValueError("invalid pool secret")
    salt = secrets.token_bytes(16)
    digest = hashlib.sha256(salt + secret.encode("utf-8")).hexdigest()
    return f"sha256${salt.hex()}${digest}"


def verify_pool_secret(secret: str, stored_hash: str) -> bool:
    """Verify a supplied pool secret against its stored salted hash."""
    try:
        scheme, salt_hex, expected = stored_hash.split("$", 2)
        if scheme != "sha256":
            return False
        salt = bytes.fromhex(salt_hex)
    except (ValueError, AttributeError):
        return False
    supplied = hashlib.sha256(salt + secret.encode("utf-8")).hexdigest()
    return hmac.compare_digest(supplied, expected)


def canonical_pool_payload(payload: Mapping[str, object]) -> bytes:
    """Serialize unsigned pool payload fields as canonical compact JSON."""
    unsigned = {key: value for key, value in payload.items() if key != "signature"}
    return json.dumps(
        unsigned,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def sign_pool_payload(payload: Mapping[str, object], secret: str | bytes) -> str:
    """Compute the hex HMAC-SHA256 signature for a structured pool payload."""
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    if not key:
        raise ValueError("pool HMAC secret must not be empty")
    return hmac.new(key, canonical_pool_payload(payload), hashlib.sha256).hexdigest()


def verify_pool_signature(
    payload: Mapping[str, object],
    signature: str | None,
    secret: str | bytes,
) -> bool:
    """Verify a pool payload signature in constant time."""
    if not signature:
        return False
    try:
        expected = sign_pool_payload(payload, secret)
    except ValueError:
        return False
    return hmac.compare_digest(expected, signature)


@dataclass(frozen=True, slots=True)
class PoolRegistrationRequest:
    """Validated pool registration fields used by admin tooling."""

    identifier: str
    name: str
    host: str
    port: int
    hidden: bool = False


def validate_pool_identifier(identifier: str) -> str:
    """Validate a pool identifier against the protocol/database constraint."""
    if not _IDENTIFIER_RE.fullmatch(identifier):
        raise InvalidPoolIdentifierError("invalid pool identifier")
    return identifier


@dataclass(frozen=True, slots=True)
class PoolRewardEntry:
    """One idempotent reward credit from a pool settlement batch."""

    entry_id: str
    username: str
    amount: Decimal

    def __post_init__(self) -> None:
        _validate_batch_component(self.entry_id, "entry id")
        try:
            validate_username(self.username)
        except InvalidUsernameError as exc:
            raise InvalidRewardBatchError("invalid reward username") from exc
        if not self.amount.is_finite() or self.amount <= 0:
            raise InvalidRewardBatchError("reward amount must be finite and positive")
        if self.amount > MAX_REWARD_AMOUNT:
            raise InvalidRewardBatchError("reward amount exceeds the per-entry cap")


@dataclass(frozen=True, slots=True)
class PoolRewardBatch:
    """A pool settlement batch with unique entry ids."""

    batch_id: str
    entries: tuple[PoolRewardEntry, ...]
    skipped: int = 0

    def __post_init__(self) -> None:
        _validate_batch_component(self.batch_id, "batch id")
        entry_ids = [entry.entry_id for entry in self.entries]
        if len(set(entry_ids)) != len(entry_ids):
            raise InvalidRewardBatchError("duplicate reward entry id")
        total = sum((entry.amount for entry in self.entries), Decimal(0))
        if total > MAX_REWARD_BATCH_TOTAL:
            raise InvalidRewardBatchError("reward batch total exceeds the cap")


def reward_idempotency_key(pool_id: str, batch_id: str, entry_id: str) -> str:
    """Build the stable `pool_id:batch_id:entry_id` idempotency key."""
    validated_pool = validate_pool_identifier(pool_id)
    _validate_batch_component(batch_id, "batch id")
    _validate_batch_component(entry_id, "entry id")
    return f"{validated_pool}:{batch_id}:{entry_id}"


def _validate_batch_component(value: str, name: str) -> None:
    if not _BATCH_COMPONENT_RE.fullmatch(value):
        raise InvalidRewardBatchError(f"invalid reward {name}")


def build_pool_registration_request(
    *,
    identifier: str,
    name: str,
    host: str,
    port: int,
    hidden: bool = False,
) -> PoolRegistrationRequest:
    """Validate all fields required to register a pool."""
    validated_identifier = validate_pool_identifier(identifier)
    validated_name = name.strip()
    if (
        not validated_name
        or len(validated_name) > MAX_POOL_NAME_LENGTH
        or any(ord(char) < 32 or ord(char) == 127 for char in validated_name)
    ):
        raise InvalidPoolNameError("invalid pool name")
    validated_host = host.strip()
    if not _HOST_RE.fullmatch(validated_host):
        raise InvalidPoolHostError("invalid pool host")
    if isinstance(port, bool) or not isinstance(port, int):
        raise InvalidPoolPortError("pool port must be an integer")
    if not MIN_POOL_PORT <= port <= MAX_POOL_PORT:
        raise InvalidPoolPortError("pool port is out of range")
    return PoolRegistrationRequest(
        identifier=validated_identifier,
        name=validated_name,
        host=validated_host,
        port=port,
        hidden=hidden,
    )
