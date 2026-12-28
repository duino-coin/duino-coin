"""Accounts domain: users, verification, password hashing, bans and trustscore."""

import re
from typing import Final

import bcrypt

USERNAME_PATTERN: Final = r"^[A-Za-z0-9_-]{1,64}$"
MAX_EMAIL_LENGTH: Final = 254
MAX_PASSWORD_BYTES: Final = 72
DEFAULT_BCRYPT_ROUNDS: Final = 12
MIN_BCRYPT_ROUNDS: Final = 4
MAX_BCRYPT_ROUNDS: Final = 31

_USERNAME_RE: Final = re.compile(USERNAME_PATTERN)
_EMAIL_RE: Final = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InvalidUsernameError(ValueError):
    """Username does not satisfy the account rules."""


class InvalidEmailError(ValueError):
    """Email address is malformed or too long."""


class InvalidPasswordError(ValueError):
    """Password is empty or exceeds the bcrypt byte limit."""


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


def validate_new_password(password: str) -> str:
    """Validate a password before bcrypt hashing."""
    if not password:
        raise InvalidPasswordError("password must not be empty")
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidPasswordError("password is not valid UTF-8") from exc
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise InvalidPasswordError("password exceeds bcrypt's 72-byte limit")
    return password


def hash_password(password: str, *, rounds: int = DEFAULT_BCRYPT_ROUNDS) -> str:
    """Hash a password with bcrypt and return the ASCII hash."""
    if not MIN_BCRYPT_ROUNDS <= rounds <= MAX_BCRYPT_ROUNDS:
        raise ValueError("bcrypt rounds must be between 4 and 31")
    validated = validate_new_password(password)
    salt = bcrypt.gensalt(rounds=rounds)
    return bcrypt.hashpw(validated.encode("utf-8"), salt).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against a bcrypt hash, treating malformed hashes as mismatch."""
    if not password or not password_hash:
        return False
    try:
        encoded_password = password.encode("utf-8")
        encoded_hash = password_hash.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if len(encoded_password) > MAX_PASSWORD_BYTES:
        return False
    try:
        return bcrypt.checkpw(encoded_password, encoded_hash)
    except ValueError:
        return False


def is_banned(ban: int) -> bool:
    """Return whether a non-negative legacy ban flag is active."""
    if ban < 0:
        raise ValueError("ban flag must not be negative")
    return ban != 0
