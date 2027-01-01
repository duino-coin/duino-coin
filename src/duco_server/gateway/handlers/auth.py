"""Authentication handlers: LOGI, DISC and session validation."""

import asyncio
import hmac
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from pydantic import SecretStr

from duco_server.domain.accounts import (
    hash_password,
    is_banned,
    verify_and_upgrade_password,
    verify_password,
)
from duco_server.gateway.protocol import DisconnectCommand, LoginCommand
from duco_server.gateway.ratelimit import RateLimiter
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.repos.users import UserRepository

LOGIN_OK_RESPONSE: Final = "OK"
LOGIN_RATE_LIMITED_RESPONSE: Final = "NO,Too many failed attempts, try again later"
LOGIN_INVALID_RESPONSE: Final = "NO,Invalid username or password"
LOGIN_UNKNOWN_USER_RESPONSE: Final = LOGIN_INVALID_RESPONSE
LOGIN_BANNED_RESPONSE: Final = "NO,This account is banned"
DISCONNECT_INVALID_AUTH_RESPONSE: Final = "NO,Incorrect password"
DISCONNECT_DISABLED_RESPONSE: Final = "NO,Admin commands disabled"
_DUMMY_PASSWORD_HASH: Final = hash_password("timing-equalization-only")


class LoginStatus(StrEnum):
    """Outcome category of a LOGI request."""

    OK = "ok"
    RATE_LIMITED = "rate_limited"
    INVALID_CREDENTIALS = "invalid_credentials"
    UNKNOWN_USER = "unknown_user"
    BANNED = "banned"


@dataclass(frozen=True, slots=True)
class LoginResult:
    """Protocol response and optional session token for a LOGI request."""

    status: LoginStatus
    response: str
    token: str | None = field(default=None, repr=False)
    retry_after_seconds: int = 0

    def __bool__(self) -> bool:
        return self.status is LoginStatus.OK


class DisconnectStatus(StrEnum):
    """Outcome category of a DISC request."""

    OK = "ok"
    RATE_LIMITED = "rate_limited"
    DISABLED = "disabled"
    INVALID_AUTH = "invalid_auth"


@dataclass(frozen=True, slots=True)
class DisconnectResult:
    """Protocol response and revoked session count for a DISC request."""

    status: DisconnectStatus
    response: str
    revoked_sessions: int = 0
    retry_after_seconds: int = 0

    def __bool__(self) -> bool:
        return self.status is DisconnectStatus.OK


class AuthHandler:
    """Handle LOGI and DISC: credentials, sessions and admin disconnects."""

    def __init__(
        self,
        *,
        users: UserRepository,
        sessions: SessionStore,
        rate_limiter: RateLimiter,
        admin_password: SecretStr | None = None,
    ) -> None:
        self._users = users
        self._sessions = sessions
        self._rate_limiter = rate_limiter
        self._admin_password = admin_password

    async def handle_login(self, command: LoginCommand, *, ip_addr: str) -> LoginResult:
        """Authenticate a user and persist Argon2id upgrades for legacy hashes."""
        ip_limit = await self._rate_limiter.check_ip(ip_addr)
        if not ip_limit.allowed:
            return LoginResult(
                status=LoginStatus.RATE_LIMITED,
                response=LOGIN_RATE_LIMITED_RESPONSE,
                retry_after_seconds=ip_limit.retry_after_seconds,
            )

        user_limit = await self._rate_limiter.check_user(command.username)
        if not user_limit.allowed:
            return LoginResult(
                status=LoginStatus.RATE_LIMITED,
                response=LOGIN_RATE_LIMITED_RESPONSE,
                retry_after_seconds=user_limit.retry_after_seconds,
            )

        record = await self._users.get_auth_record(command.username)
        if record is None:
            await asyncio.to_thread(verify_password, command.password, _DUMMY_PASSWORD_HASH)
            return LoginResult(
                status=LoginStatus.UNKNOWN_USER,
                response=LOGIN_UNKNOWN_USER_RESPONSE,
            )

        verification = await asyncio.to_thread(
            verify_and_upgrade_password,
            command.password,
            record.password_hash,
        )
        if not verification.valid:
            return LoginResult(
                status=LoginStatus.INVALID_CREDENTIALS,
                response=LOGIN_INVALID_RESPONSE,
            )

        if is_banned(record.ban):
            return LoginResult(
                status=LoginStatus.BANNED,
                response=LOGIN_BANNED_RESPONSE,
            )

        if verification.replacement_hash is not None:
            await self._users.replace_password_hash(
                command.username,
                verification.replacement_hash,
                expected_password_hash=record.password_hash,
            )

        token = await self._sessions.create(command.username)
        return LoginResult(
            status=LoginStatus.OK,
            response=LOGIN_OK_RESPONSE,
            token=token,
        )

    async def handle_disconnect(
        self,
        command: DisconnectCommand,
        *,
        ip_addr: str,
    ) -> DisconnectResult:
        """Invalidate every session of a user after verifying the admin secret."""
        if self._admin_password is None:
            return DisconnectResult(
                status=DisconnectStatus.DISABLED,
                response=DISCONNECT_DISABLED_RESPONSE,
            )

        ip_limit = await self._rate_limiter.check_ip(ip_addr)
        if not ip_limit.allowed:
            return DisconnectResult(
                status=DisconnectStatus.RATE_LIMITED,
                response=LOGIN_RATE_LIMITED_RESPONSE,
                retry_after_seconds=ip_limit.retry_after_seconds,
            )

        expected = self._admin_password.get_secret_value().encode("utf-8")
        if not hmac.compare_digest(command.password.encode("utf-8"), expected):
            return DisconnectResult(
                status=DisconnectStatus.INVALID_AUTH,
                response=DISCONNECT_INVALID_AUTH_RESPONSE,
            )

        revoked = await self._sessions.revoke_user_sessions(command.username)
        return DisconnectResult(
            status=DisconnectStatus.OK,
            response=f"OK,Added {command.username} to disconnect list",
            revoked_sessions=revoked,
        )

    async def revoke_session(self, token: str) -> bool:
        """Revoke a session token, for example when its connection closes."""
        return await self._sessions.revoke(token)
