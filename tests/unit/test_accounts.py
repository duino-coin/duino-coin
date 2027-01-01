"""Tests for account validation and password hashing/migration."""

import bcrypt
import pytest
from argon2 import PasswordHasher

from duco_server.domain.accounts import (
    InvalidEmailError,
    InvalidPasswordError,
    InvalidUsernameError,
    PasswordVerification,
    hash_password,
    is_banned,
    needs_rehash,
    normalize_email,
    validate_new_password,
    validate_username,
    verify_and_upgrade_password,
    verify_password,
)


def _legacy_bcrypt_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")


@pytest.mark.parametrize(
    "username",
    ["alice", "Alice-01", "user_name", "a" * 64, "123"],
)
def test_validate_username_accepts_valid_names(username: str) -> None:
    assert validate_username(username) == username


@pytest.mark.parametrize(
    "username",
    ["", "a" * 65, "bad user", "bad!name", "josé", "a\nb", "a.b"],
)
def test_validate_username_rejects_invalid_names(username: str) -> None:
    with pytest.raises(InvalidUsernameError, match="username"):
        validate_username(username)


def test_normalize_email_trims_lowercases_and_validates() -> None:
    assert normalize_email("  Alice@Example.COM ") == "alice@example.com"


@pytest.mark.parametrize(
    "email",
    ["", "no-at-sign", "a@b", "a b@example.com", "@example.com", "a@example.com " * 20],
)
def test_normalize_email_rejects_invalid_addresses(email: str) -> None:
    with pytest.raises(InvalidEmailError, match="email"):
        normalize_email(email)


def test_validate_new_password_checks_length_and_encoding() -> None:
    assert validate_new_password("longenough") == "longenough"
    assert validate_new_password("a" * 1024) == "a" * 1024
    assert validate_new_password("a" * 80) == "a" * 80

    with pytest.raises(InvalidPasswordError, match="empty"):
        validate_new_password("")
    with pytest.raises(InvalidPasswordError, match="at least 8"):
        validate_new_password("short")
    with pytest.raises(InvalidPasswordError, match="1024-byte"):
        validate_new_password("a" * 1025)
    with pytest.raises(InvalidPasswordError, match="UTF-8"):
        validate_new_password("\ud800")


def test_hash_and_verify_password_with_argon2() -> None:
    password_hash = hash_password("correct horse")
    assert password_hash.startswith("$argon2id$")
    assert verify_password("correct horse", password_hash) is True
    assert verify_password("wrong horse", password_hash) is False


def test_hash_password_allows_passwords_longer_than_bcrypt_limit() -> None:
    long_password = "a" * 80
    password_hash = hash_password(long_password)
    assert verify_password(long_password, password_hash) is True


def test_verify_accepts_legacy_bcrypt_hash() -> None:
    legacy_hash = _legacy_bcrypt_hash("old-secret")
    assert legacy_hash.startswith("$2")
    assert verify_password("old-secret", legacy_hash) is True
    assert verify_password("wrong-secret", legacy_hash) is False
    assert verify_password("a" * 73, legacy_hash) is False


def test_needs_rehash_detects_legacy_and_outdated_hashes() -> None:
    legacy_hash = _legacy_bcrypt_hash("secret")
    weak_argon_hash = PasswordHasher(
        time_cost=1,
        memory_cost=1024,
        parallelism=1,
    ).hash("secret")
    current_hash = hash_password("secret")

    assert needs_rehash(legacy_hash) is True
    assert needs_rehash(weak_argon_hash) is True
    assert needs_rehash(current_hash) is False
    assert needs_rehash("not-a-hash") is False
    assert needs_rehash("$argon2id$invalid") is False


def test_verify_and_upgrade_password_migrates_legacy_bcrypt() -> None:
    legacy_hash = _legacy_bcrypt_hash("old-secret")
    result = verify_and_upgrade_password("old-secret", legacy_hash)

    assert result.valid is True
    assert result.replacement_hash is not None
    assert result.replacement_hash.startswith("$argon2id$")
    assert verify_password("old-secret", result.replacement_hash) is True
    assert "old-secret" not in repr(result)


def test_verify_and_upgrade_password_keeps_current_argon2() -> None:
    current_hash = hash_password("secret")
    assert verify_and_upgrade_password("secret", current_hash) == PasswordVerification(valid=True)
    assert verify_and_upgrade_password("wrong", current_hash) == PasswordVerification(valid=False)


def test_verify_and_upgrade_password_upgrades_weak_argon2() -> None:
    weak_hash = PasswordHasher(
        time_cost=1,
        memory_cost=1024,
        parallelism=1,
    ).hash("secret")
    result = verify_and_upgrade_password("secret", weak_hash)
    assert result.valid is True
    assert result.replacement_hash is not None
    assert needs_rehash(result.replacement_hash) is False


def test_verify_password_handles_malformed_or_unsupported_inputs() -> None:
    current_hash = hash_password("secret")
    assert verify_password("", current_hash) is False
    assert verify_password("secret", "") is False
    assert verify_password("secret", "not-a-bcrypt-hash") is False
    assert verify_password("secret", "$argon2id$invalid") is False
    assert verify_password("secret", "$2b$invalid") is False
    assert verify_password("secret", "not-utf8\ud800") is False
    assert verify_password("\ud800", current_hash) is False


def test_verify_password_accepts_unicode_password() -> None:
    password_hash = hash_password("contraseña-ñ")
    assert verify_password("contraseña-ñ", password_hash) is True
    assert verify_password("contrasena-n", password_hash) is False


def test_is_banned() -> None:
    assert is_banned(0) is False
    assert is_banned(1) is True
    assert is_banned(2) is True
    with pytest.raises(ValueError, match="negative"):
        is_banned(-1)
