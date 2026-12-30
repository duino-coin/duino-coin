"""Tests for environment-backed settings."""

from collections.abc import Iterator

import pytest
from pydantic import ValidationError

from duco_server.config import (
    AdminSettings,
    Settings,
    get_admin_settings,
    get_settings,
    parse_ports,
)


@pytest.fixture(autouse=True)
def clear_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    get_admin_settings.cache_clear()
    yield
    get_settings.cache_clear()
    get_admin_settings.cache_clear()


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    settings = Settings(_env_file=None)
    assert settings.database_url == "postgresql://duco:duco@localhost:5432/duco"
    assert settings.redis_url == "redis://localhost:6379/0"
    assert settings.hmac_secret.get_secret_value() == "super-secret"
    assert settings.pool_password is None
    assert settings.admin_password is None
    assert settings.server_ver == "2.0.0"
    assert settings.ports == "2806-2815"
    assert settings.health_host == "127.0.0.1"
    assert settings.health_port is None
    assert settings.log_level == "INFO"
    assert settings.smtp_host is None
    assert settings.google_client_id is None
    assert "super-secret" not in repr(settings)


def test_admin_settings_only_require_database_and_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.delenv("HMAC_SECRET", raising=False)
    settings = AdminSettings(_env_file=None)
    assert settings.database_url == "postgresql://duco:duco@localhost:5432/duco"
    assert settings.redis_url == "redis://localhost:6379/0"
    assert settings.tronscan_api_key is None

    cached = get_admin_settings()
    assert cached is get_admin_settings()


def test_admin_settings_reject_database_url_without_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    with pytest.raises(ValidationError, match="non-empty database password"):
        AdminSettings(_env_file=None)


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    first = get_settings()
    second = get_settings()
    assert first is second


def test_missing_required_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("HMAC_SECRET", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql://duco@localhost:5432/duco",
        "postgresql://duco:@localhost:5432/duco",
    ],
)
def test_database_url_without_password_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    with pytest.raises(ValidationError, match="non-empty database password"):
        Settings(_env_file=None)


def test_parse_ports_supports_ranges_lists_and_whitespace() -> None:
    assert parse_ports("2806-2808") == (2806, 2807, 2808)
    assert parse_ports(" 2806, 2809 ") == (2806, 2809)
    assert parse_ports("2806-2807,2810") == (2806, 2807, 2810)


@pytest.mark.parametrize(
    "spec",
    [
        "",
        " ",
        "2806,",
        "2806,,2807",
        "abc",
        "0",
        "65536",
        "-1",
        "2808-2806",
        "2806-abc",
        "2806-2807-2808",
        "2806,2806",
        "2806-2806,2806",
    ],
)
def test_parse_ports_rejects_invalid_specs(spec: str) -> None:
    with pytest.raises(ValueError, match=r"PORTS|port"):
        parse_ports(spec)


def test_settings_reads_pool_management_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    monkeypatch.setenv("POOL_PASSWORD", "pool-secret")
    settings = Settings(_env_file=None)
    assert settings.pool_password is not None
    assert settings.pool_password.get_secret_value() == "pool-secret"
    assert "pool-secret" not in repr(settings)


def test_settings_rejects_empty_pool_management_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    monkeypatch.setenv("POOL_PASSWORD", "")
    with pytest.raises(ValidationError, match="POOL_PASSWORD"):
        Settings(_env_file=None)


def test_settings_reads_admin_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret")
    settings = Settings(_env_file=None)
    assert settings.admin_password is not None
    assert settings.admin_password.get_secret_value() == "admin-secret"
    assert "admin-secret" not in repr(settings)


def test_settings_rejects_empty_admin_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    with pytest.raises(ValidationError, match="ADMIN_PASSWORD"):
        Settings(_env_file=None)


def test_settings_rejects_invalid_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    monkeypatch.setenv("PORTS", "99999")
    with pytest.raises(ValidationError, match="port"):
        Settings(_env_file=None)
