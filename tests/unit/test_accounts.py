"""Tests for account validation and bcrypt password handling."""

import pytest

from duco_server.domain.accounts import (
    DEFAULT_BCRYPT_ROUNDS,
    InvalidEmailError,
    InvalidPasswordError,
    InvalidUsernameError,
    hash_password,
    is_banned,
    normalize_email,
    validate_new_password,
    validate_username,
    verify_password,
)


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
    assert validate_new_password("short") == "short"
    assert validate_new_password("a" * 72) == "a" * 72

    with pytest.raises(InvalidPasswordError, match="empty"):
        validate_new_password("")
    with pytest.raises(InvalidPasswordError, match="72-byte"):
        validate_new_password("a" * 73)
    with pytest.raises(InvalidPasswordError, match="72-byte"):
        validate_new_password("é" * 37)
    with pytest.raises(InvalidPasswordError, match="UTF-8"):
        validate_new_password("\ud800")


def test_hash_and_verify_password() -> None:
    password_hash = hash_password("correct horse", rounds=4)
    assert password_hash.startswith("$2b$04$")
    assert verify_password("correct horse", password_hash) is True
    assert verify_password("wrong horse", password_hash) is False


def test_default_bcrypt_rounds() -> None:
    assert DEFAULT_BCRYPT_ROUNDS == 12


def test_hash_password_rejects_invalid_rounds() -> None:
    with pytest.raises(ValueError, match="rounds"):
        hash_password("secret", rounds=3)
    with pytest.raises(ValueError, match="rounds"):
        hash_password("secret", rounds=32)


def test_verify_password_handles_malformed_or_unsupported_inputs() -> None:
    password_hash = hash_password("secret", rounds=4)
    assert verify_password("", password_hash) is False
    assert verify_password("secret", "") is False
    assert verify_password("secret", "not-a-bcrypt-hash") is False
    assert verify_password("a" * 73, password_hash) is False
    assert verify_password("secret", "not-utf8\ud800") is False
    assert verify_password("\ud800", password_hash) is False


def test_verify_password_accepts_unicode_password() -> None:
    password_hash = hash_password("contraseña-ñ", rounds=4)
    assert verify_password("contraseña-ñ", password_hash) is True
    assert verify_password("contrasena-n", password_hash) is False


def test_is_banned() -> None:
    assert is_banned(0) is False
    assert is_banned(1) is True
    assert is_banned(2) is True
    with pytest.raises(ValueError, match="negative"):
        is_banned(-1)
