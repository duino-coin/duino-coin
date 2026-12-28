"""Pools domain: registration validation, sync and payload rules."""

import re
from dataclasses import dataclass
from typing import Final

POOL_IDENTIFIER_PATTERN: Final = r"^[A-Za-z0-9_.-]{1,64}$"
POOL_HOST_PATTERN: Final = r"^\S{1,255}$"
MAX_POOL_NAME_LENGTH: Final = 128
MIN_POOL_PORT: Final = 1
MAX_POOL_PORT: Final = 65535

_IDENTIFIER_RE: Final = re.compile(POOL_IDENTIFIER_PATTERN)
_HOST_RE: Final = re.compile(POOL_HOST_PATTERN)


class InvalidPoolIdentifierError(ValueError):
    """Pool identifier is malformed."""


class InvalidPoolNameError(ValueError):
    """Pool name is empty, too long or contains control characters."""


class InvalidPoolHostError(ValueError):
    """Pool host is malformed or too long."""


class InvalidPoolPortError(ValueError):
    """Pool port is outside the valid TCP range."""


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
