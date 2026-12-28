"""Application configuration loaded from the environment with pydantic-settings."""

from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_database_url_password(url: str) -> str:
    """Require a database URL to contain a non-empty password."""
    password = urlsplit(url).password
    if not password:
        raise ValueError("DATABASE_URL must include a non-empty database password")
    return url


class Settings(BaseSettings):
    """Validated runtime settings for the gateway and workers."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str
    redis_url: str
    hmac_secret: SecretStr
    server_ver: str = "2.0.0"
    ports: str = "2806-2815"
    log_level: str = "INFO"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    duco_email: str | None = None
    duco_email_pass: SecretStr | None = None
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None

    @field_validator("database_url")
    @classmethod
    def _database_url_has_password(cls, value: str) -> str:
        return validate_database_url_password(value)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide cached settings instance."""
    return Settings()  # type: ignore[call-arg]
