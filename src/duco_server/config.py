"""Application configuration loaded from the environment with pydantic-settings."""

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_database_url_password(url: str) -> str:
    """Require a database URL to contain a non-empty password."""
    password = urlsplit(url).password
    if not password:
        raise ValueError("DATABASE_URL must include a non-empty database password")
    return url


def parse_cidrs(spec: str) -> tuple[str, ...]:
    """Parse a comma-separated list of IPv4/IPv6 CIDR blocks."""
    from ipaddress import ip_network

    networks: list[str] = []
    seen: set[str] = set()
    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            continue
        try:
            normalized = str(ip_network(part, strict=False))
        except ValueError as exc:
            raise ValueError(f"invalid CIDR: {part}") from exc
        if normalized not in seen:
            seen.add(normalized)
            networks.append(normalized)
    return tuple(networks)


def parse_ports(spec: str) -> tuple[int, ...]:
    """Parse a comma-separated list of ports and inclusive port ranges."""
    if not spec or not spec.strip():
        raise ValueError("PORTS must not be empty")
    ports: list[int] = []
    seen: set[int] = set()
    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            raise ValueError("PORTS contains an empty entry")
        if "-" in part:
            start_text, separator, end_text = part.partition("-")
            if not separator or "-" in end_text:
                raise ValueError(f"invalid port range: {part}")
            try:
                start = int(start_text)
                end = int(end_text)
            except ValueError as exc:
                raise ValueError(f"invalid port range: {part}") from exc
            if start > end:
                raise ValueError(f"invalid port range: {part}")
            values = range(start, end + 1)
        else:
            try:
                values = range(int(part), int(part) + 1)
            except ValueError as exc:
                raise ValueError(f"invalid port: {part}") from exc
        for port in values:
            if not 1 <= port <= 65535:
                raise ValueError(f"port out of range: {port}")
            if port in seen:
                raise ValueError(f"duplicate port: {port}")
            seen.add(port)
            ports.append(port)
    return tuple(ports)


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
    pool_password: SecretStr | None = None
    admin_password: SecretStr | None = None
    server_ver: str = "4.0"
    ports: str = "2806-2815"
    health_host: str = "127.0.0.1"
    health_port: int | None = None
    metrics_token: SecretStr | None = None
    trusted_proxy_cidrs: str = ""
    tls_certfile: str | None = None
    tls_keyfile: str | None = None
    tls_client_ca: str | None = None
    tls_require_client_cert: bool = False
    pool_tls_certfile: str | None = None
    pool_tls_keyfile: str | None = None
    pool_tls_cafile: str | None = None
    pool_require_hmac: bool = False
    pool_curve_file: str = "config/curve.json"
    log_level: str = "INFO"
    log_file: str | None = None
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

    @field_validator("pool_password")
    @classmethod
    def _pool_password_not_empty(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value():
            raise ValueError("POOL_PASSWORD must not be empty")
        return value

    @field_validator("admin_password")
    @classmethod
    def _admin_password_not_empty(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value():
            raise ValueError("ADMIN_PASSWORD must not be empty")
        return value

    @field_validator("ports")
    @classmethod
    def _ports_are_valid(cls, value: str) -> str:
        parse_ports(value)
        return value

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def _trusted_proxies_are_valid(cls, value: str) -> str:
        parse_cidrs(value)
        return value

    @field_validator("metrics_token", mode="before")
    @classmethod
    def _empty_metrics_token_is_unset(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    @field_validator("health_host")
    @classmethod
    def _health_host_is_valid(cls, value: str) -> str:
        if (
            not value
            or value.strip() != value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("HEALTH_HOST must be a non-empty single line")
        return value

    @field_validator("health_port")
    @classmethod
    def _health_port_is_valid(cls, value: int | None) -> int | None:
        if value is not None and not 1 <= value <= 65535:
            raise ValueError("HEALTH_PORT must be between 1 and 65535")
        return value

    @field_validator(
        "tls_certfile",
        "tls_keyfile",
        "tls_client_ca",
        "pool_tls_certfile",
        "pool_tls_keyfile",
        "pool_tls_cafile",
        "pool_curve_file",
        "log_file",
    )
    @classmethod
    def _tls_paths_are_valid(cls, value: str | None) -> str | None:
        if value is not None and (not value or value.strip() != value):
            raise ValueError("TLS paths must not be empty or padded with whitespace")
        return value

    @model_validator(mode="after")
    def _validate_tls_settings(self) -> "Settings":
        if bool(self.tls_certfile) != bool(self.tls_keyfile):
            raise ValueError("TLS_CERTFILE and TLS_KEYFILE must be set together")
        if self.tls_client_ca and not self.tls_certfile:
            raise ValueError("TLS_CLIENT_CA requires TLS_CERTFILE and TLS_KEYFILE")
        if self.tls_require_client_cert and not self.tls_client_ca:
            raise ValueError("TLS_REQUIRE_CLIENT_CERT requires TLS_CLIENT_CA")
        if bool(self.pool_tls_certfile) != bool(self.pool_tls_keyfile):
            raise ValueError("POOL_TLS_CERTFILE and POOL_TLS_KEYFILE must be set together")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide cached settings instance."""
    return Settings()  # type: ignore[call-arg]


class AdminSettings(BaseSettings):
    """Minimal validated settings for admin CLI/TUI tools."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str
    redis_url: str
    tronscan_api_key: SecretStr | None = None
    server_ver: str = "4.0"
    pool_rewards_file: str = "config/poolrewards.json"
    exporter_output_dir: str = "config"
    exporter_public_dir: str = "."
    exporter_jailed_file: str = "config/jailed.txt"
    exporter_notices_dir: str | None = None
    exporter_legacy_compat: bool = False
    log_file: str | None = None
    log_level: str = "INFO"

    @field_validator("database_url")
    @classmethod
    def _database_url_has_password(cls, value: str) -> str:
        return validate_database_url_password(value)


@lru_cache
def get_admin_settings() -> AdminSettings:
    """Return the process-wide cached admin settings instance."""
    return AdminSettings()  # type: ignore[call-arg]


class BackupSettings(BaseSettings):
    """Validated settings for the PITR backup worker."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    backup_tool: Literal["pgbackrest", "wal-g", "pg_dump"] = "pgbackrest"
    backup_stanza: str = "duco"
    backup_pgdata: str | None = None
    backup_binary: str | None = None
    backup_dir: str = "/backups"
    backup_retention_days: int = 14

    @field_validator("backup_stanza")
    @classmethod
    def _stanza_is_valid(cls, value: str) -> str:
        if (
            not value
            or value.strip() != value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("BACKUP_STANZA must be a non-empty single line")
        return value

    @field_validator("backup_pgdata", "backup_binary")
    @classmethod
    def _optional_paths_are_non_empty(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or value.strip() != value):
            raise ValueError("backup paths must not be empty or padded with whitespace")
        return value

    @field_validator("backup_dir")
    @classmethod
    def _backup_dir_is_valid(cls, value: str) -> str:
        if (
            not value
            or value.strip() != value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("backup directory must be a non-empty single line")
        return value

    @field_validator("backup_retention_days")
    @classmethod
    def _backup_retention_positive(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("backup retention days must be positive")
        return value


@lru_cache
def get_backup_settings() -> BackupSettings:
    """Return the process-wide cached backup settings instance."""
    return BackupSettings()


class FirewallSettings(BaseSettings):
    """Settings for the legacy csf-compatible firewall backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    firewall_binary: str = "csf"
    firewall_timeout_seconds: float = 10.0
    firewall_whitelist_path: str = "config/whitelisted.txt"
    firewall_deny_path: str = "/etc/csf/csf.deny"
    firewall_tempban_path: str = "/var/lib/csf/csf.tempban"

    @field_validator(
        "firewall_binary",
        "firewall_whitelist_path",
        "firewall_deny_path",
        "firewall_tempban_path",
    )
    @classmethod
    def _paths_are_valid(cls, value: str) -> str:
        if (
            not value
            or value.strip() != value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("firewall paths must be non-empty single lines")
        return value

    @field_validator("firewall_timeout_seconds")
    @classmethod
    def _timeout_is_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("FIREWALL_TIMEOUT_SECONDS must be positive")
        return value


@lru_cache
def get_firewall_settings() -> FirewallSettings:
    """Return the process-wide cached firewall settings instance."""
    return FirewallSettings()


class MailSettings(BaseSettings):
    """Settings for direct SMTP delivery of legacy notification emails."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    duco_email: str | None = None
    duco_email_pass: SecretStr | None = None
    smtp_timeout_seconds: float = 15.0

    @field_validator("smtp_port")
    @classmethod
    def _port_is_valid(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("SMTP_PORT must be between 1 and 65535")
        return value

    @field_validator("smtp_timeout_seconds")
    @classmethod
    def _timeout_is_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("SMTP_TIMEOUT_SECONDS must be positive")
        return value


@lru_cache
def get_mail_settings() -> MailSettings:
    """Return the process-wide cached mail settings instance."""
    return MailSettings()
