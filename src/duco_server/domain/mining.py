"""Mining domain: active miner heartbeats, share validation and block generation."""

from dataclasses import dataclass
from ipaddress import ip_address
from math import isfinite
from typing import Final

from duco_server.domain.accounts import InvalidUsernameError, validate_username

MAX_THREAD_ID_LENGTH: Final = 255
MAX_MINER_TEXT_LENGTH: Final = 256


class InvalidMinerSessionError(ValueError):
    """Miner heartbeat fields do not satisfy the session rules."""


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
