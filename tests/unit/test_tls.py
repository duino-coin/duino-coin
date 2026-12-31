"""Tests for TLS/mTLS context helpers and settings validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from duco_server.config import Settings
from duco_server.infra.tls import create_client_ssl_context, create_server_ssl_context


def _settings(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> Settings:
    monkeypatch.setenv("DATABASE_URL", "postgresql://duco:duco@localhost:5432/duco")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("HMAC_SECRET", "super-secret")
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def test_tls_settings_require_cert_and_key_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValidationError, match="TLS_CERTFILE and TLS_KEYFILE"):
        _settings(monkeypatch, tls_certfile="cert.pem")
    with pytest.raises(ValidationError, match="TLS_CLIENT_CA requires"):
        _settings(monkeypatch, tls_client_ca="ca.pem")
    with pytest.raises(ValidationError, match="TLS_REQUIRE_CLIENT_CERT"):
        _settings(
            monkeypatch,
            tls_certfile="cert.pem",
            tls_keyfile="key.pem",
            tls_require_client_cert=True,
        )
    with pytest.raises(ValidationError, match="POOL_TLS_CERTFILE"):
        _settings(monkeypatch, pool_tls_certfile="client.pem")
    with pytest.raises(ValidationError, match="TLS paths"):
        _settings(monkeypatch, tls_certfile=" cert.pem ")


def test_tls_settings_accept_valid_combinations(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(
        monkeypatch,
        tls_certfile="cert.pem",
        tls_keyfile="key.pem",
        tls_client_ca="ca.pem",
        tls_require_client_cert=True,
        pool_tls_certfile="pcert.pem",
        pool_tls_keyfile="pkey.pem",
        pool_tls_cafile="pca.pem",
    )
    assert settings.tls_require_client_cert is True
    assert settings.pool_tls_cafile == "pca.pem"


def test_tls_context_builders_validate_inputs() -> None:
    with pytest.raises(ValueError, match="require_client_cert"):
        create_server_ssl_context(
            certfile="cert.pem",
            keyfile="key.pem",
            require_client_cert=True,
        )
    with pytest.raises(ValueError, match="together"):
        create_client_ssl_context(certfile="client.pem")
    with pytest.raises(FileNotFoundError):
        create_server_ssl_context(
            certfile="missing-cert.pem",
            keyfile="missing-key.pem",
        )
    with pytest.raises(FileNotFoundError):
        create_client_ssl_context(cafile="missing-ca.pem")
