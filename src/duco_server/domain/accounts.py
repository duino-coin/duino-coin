"""Accounts domain: users, verification, password hashing, bans and trustscore."""

import re
from dataclasses import dataclass, field
from typing import Final

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

USERNAME_PATTERN: Final = r"^[A-Za-z0-9_-]{1,64}$"
MAX_EMAIL_LENGTH: Final = 254
MAX_PASSWORD_BYTES: Final = 1024
MIN_PASSWORD_BYTES: Final = 8
MAX_BCRYPT_PASSWORD_BYTES: Final = 72

_USERNAME_RE: Final = re.compile(USERNAME_PATTERN)
_EMAIL_RE: Final = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PASSWORD_HASHER: Final = PasswordHasher()
_BCRYPT_PREFIXES: Final = ("$2a$", "$2b$", "$2y$")


class InvalidUsernameError(ValueError):
    """Username does not satisfy the account rules."""


class InvalidEmailError(ValueError):
    """Email address is malformed or too long."""


class InvalidPasswordError(ValueError):
    """Password is empty or exceeds the supported byte limit."""


@dataclass(frozen=True, slots=True)
class PasswordVerification:
    """Result of verifying a password and optionally producing an upgraded hash."""

    valid: bool
    replacement_hash: str | None = field(default=None, repr=False)


def validate_username(username: str) -> str:
    """Validate a username against the database constraint."""
    if not _USERNAME_RE.fullmatch(username):
        raise InvalidUsernameError("invalid username")
    return username


def normalize_email(email: str) -> str:
    """Trim, lowercase and validate an email address."""
    normalized = email.strip().lower()
    if len(normalized) > MAX_EMAIL_LENGTH or not _EMAIL_RE.fullmatch(normalized):
        raise InvalidEmailError("invalid email")
    return normalized


def _validate_password_bytes(password: str, *, enforce_minimum: bool) -> str:
    if not password:
        raise InvalidPasswordError("password must not be empty")
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidPasswordError("password is not valid UTF-8") from exc
    if enforce_minimum and len(encoded) < MIN_PASSWORD_BYTES:
        raise InvalidPasswordError("password must be at least 8 bytes")
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise InvalidPasswordError("password exceeds the 1024-byte limit")
    return password


def validate_new_password(password: str) -> str:
    """Validate a new/changed password before hashing (minimum length policy)."""
    return _validate_password_bytes(password, enforce_minimum=True)


def hash_password(password: str) -> str:
    """Hash a password with Argon2id; legacy short passwords may still be upgraded."""
    validated = _validate_password_bytes(password, enforce_minimum=False)
    return _PASSWORD_HASHER.hash(validated)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify an Argon2id hash or a legacy bcrypt hash."""
    if not password or not password_hash:
        return False
    try:
        encoded_password = password.encode("utf-8")
    except UnicodeEncodeError:
        return False

    if password_hash.startswith("$argon2"):
        try:
            return _PASSWORD_HASHER.verify(password_hash, password)
        except (VerificationError, ValueError):
            return False

    if password_hash.startswith(_BCRYPT_PREFIXES):
        if len(encoded_password) > MAX_BCRYPT_PASSWORD_BYTES:
            return False
        try:
            encoded_hash = password_hash.encode("utf-8")
            return bcrypt.checkpw(encoded_password, encoded_hash)
        except (ValueError, UnicodeError):
            return False

    return False


def needs_rehash(password_hash: str) -> bool:
    """Return whether a stored hash should be replaced with current Argon2id parameters."""
    if password_hash.startswith(_BCRYPT_PREFIXES):
        return True
    if password_hash.startswith("$argon2"):
        try:
            return _PASSWORD_HASHER.check_needs_rehash(password_hash)
        except (InvalidHashError, ValueError):
            return False
    return False


def verify_and_upgrade_password(password: str, password_hash: str) -> PasswordVerification:
    """Verify a password and produce an Argon2id replacement for legacy hashes."""
    if not verify_password(password, password_hash):
        return PasswordVerification(valid=False)
    if needs_rehash(password_hash):
        return PasswordVerification(valid=True, replacement_hash=hash_password(password))
    return PasswordVerification(valid=True)


def is_banned(ban: int) -> bool:
    """Return whether a non-negative legacy ban flag is active."""
    if ban < 0:
        raise ValueError("ban flag must not be negative")
    return ban != 0
