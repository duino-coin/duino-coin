"""Account management handlers: REGI registration and CHGP password change."""

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from duco_server.domain.accounts import (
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
from duco_server.gateway.protocol import ChangePasswordCommand, RegisterCommand
from duco_server.gateway.ratelimit import RateLimiter, RateLimitPolicy
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.repos.users import CreateUserOutcome, UserRepository

REGISTER_OK_RESPONSE: Final = "OK"
REGISTER_RATE_LIMITED_RESPONSE: Final = "NO,Too many attempts, try again later"
REGISTER_INVALID_USERNAME_RESPONSE: Final = "NO,You have used unallowed characters in the username"
REGISTER_INVALID_CREDENTIAL_RESPONSE: Final = "NO,Invalid password"
REGISTER_INVALID_EMAIL_RESPONSE: Final = "NO,You have provided an invalid e-mail address"
REGISTER_USERNAME_TAKEN_RESPONSE: Final = "NO,This username is already registered"
REGISTER_EMAIL_TAKEN_RESPONSE: Final = "NO,This e-mail address was already used"

CHGP_OK_RESPONSE: Final = "OK,Your password has been changed"
CHGP_MISMATCH_RESPONSE: Final = "NO,Your old password doesn't match!"
CHGP_NOT_LOGGED_IN_RESPONSE: Final = "NO,Not logged in"
CHGP_UNKNOWN_ACCOUNT_RESPONSE: Final = "NO,This account doesn't exist"
CHGP_BANNED_RESPONSE: Final = "NO,This account is banned"
CHGP_INVALID_CREDENTIAL_RESPONSE: Final = "NO,Invalid password"
CHGP_RATE_LIMITED_RESPONSE: Final = "NO,Too many attempts, try again later"

MAX_PASSWORD_CHANGE_ATTEMPTS: Final = 3
REGISTER_NAME_POLICY: Final = RateLimitPolicy(capacity=5, refill_per_second=0.05)
REGISTER_EMAIL_POLICY: Final = RateLimitPolicy(capacity=5, refill_per_second=0.05)


class RegisterStatus(StrEnum):
    """Outcome category of a REGI request."""

    OK = "ok"
    RATE_LIMITED = "rate_limited"
    INVALID_USERNAME = "invalid_username"
    INVALID_CREDENTIAL = "invalid_credential"
    INVALID_EMAIL = "invalid_email"
    USERNAME_TAKEN = "username_taken"
    EMAIL_TAKEN = "email_taken"


@dataclass(frozen=True, slots=True)
class RegisterResult:
    """Protocol response for a REGI request."""

    status: RegisterStatus
    response: str
    retry_after_seconds: int = 0

    def __bool__(self) -> bool:
        return self.status is RegisterStatus.OK


class ChangePasswordStatus(StrEnum):
    """Outcome category of a CHGP request."""

    OK = "ok"
    NOT_LOGGED_IN = "not_logged_in"
    RATE_LIMITED = "rate_limited"
    INVALID_CREDENTIAL = "invalid_credential"
    UNKNOWN_ACCOUNT = "unknown_account"
    OLD_CREDENTIAL_MISMATCH = "old_credential_mismatch"
    BANNED = "banned"


@dataclass(frozen=True, slots=True)
class ChangePasswordResult:
    """Protocol response for a CHGP request."""

    status: ChangePasswordStatus
    response: str
    retry_after_seconds: int = 0

    def __bool__(self) -> bool:
        return self.status is ChangePasswordStatus.OK


class AccountHandler:
    """Handle REGI registration and CHGP password changes."""

    def __init__(
        self,
        *,
        users: UserRepository,
        sessions: SessionStore,
        rate_limiter: RateLimiter,
    ) -> None:
        self._users = users
        self._sessions = sessions
        self._rate_limiter = rate_limiter

    async def handle_register(
        self,
        command: RegisterCommand,
        *,
        ip_addr: str,
    ) -> RegisterResult:
        """Validate registration data, hash the password and insert a new account."""
        ip_limit = await self._rate_limiter.check_ip(ip_addr)
        if not ip_limit.allowed:
            return RegisterResult(
                status=RegisterStatus.RATE_LIMITED,
                response=REGISTER_RATE_LIMITED_RESPONSE,
                retry_after_seconds=ip_limit.retry_after_seconds,
            )

        try:
            username = validate_username(command.username)
        except InvalidUsernameError:
            return RegisterResult(
                status=RegisterStatus.INVALID_USERNAME,
                response=REGISTER_INVALID_USERNAME_RESPONSE,
            )

        try:
            password = validate_new_password(command.password)
        except InvalidPasswordError:
            return RegisterResult(
                status=RegisterStatus.INVALID_CREDENTIAL,
                response=REGISTER_INVALID_CREDENTIAL_RESPONSE,
            )

        try:
            email = normalize_email(command.email)
        except InvalidEmailError:
            return RegisterResult(
                status=RegisterStatus.INVALID_EMAIL,
                response=REGISTER_INVALID_EMAIL_RESPONSE,
            )

        check = getattr(self._rate_limiter, "check", None)
        if callable(check):
            for scope, key, policy in (
                ("register_name", username.lower(), REGISTER_NAME_POLICY),
                ("register_email", email.lower(), REGISTER_EMAIL_POLICY),
            ):
                limited = await check(scope, key, policy=policy)
                if not limited.allowed:
                    return RegisterResult(
                        status=RegisterStatus.RATE_LIMITED,
                        response=REGISTER_RATE_LIMITED_RESPONSE,
                        retry_after_seconds=limited.retry_after_seconds,
                    )

        password_hash = await asyncio.to_thread(hash_password, password)
        outcome = await self._users.create_user(
            username=username,
            password_hash=password_hash,
            email=email,
        )
        if outcome is CreateUserOutcome.USERNAME_TAKEN:
            return RegisterResult(
                status=RegisterStatus.USERNAME_TAKEN,
                response=REGISTER_USERNAME_TAKEN_RESPONSE,
            )
        if outcome is CreateUserOutcome.EMAIL_TAKEN:
            return RegisterResult(
                status=RegisterStatus.EMAIL_TAKEN,
                response=REGISTER_EMAIL_TAKEN_RESPONSE,
            )
        return RegisterResult(
            status=RegisterStatus.OK,
            response=REGISTER_OK_RESPONSE,
        )

    async def handle_change_password(
        self,
        command: ChangePasswordCommand,
        *,
        session_token: str | None,
    ) -> ChangePasswordResult:
        """Verify the old password and replace the stored hash with Argon2id."""
        session = await self._sessions.get(session_token or "")
        if session is None:
            return ChangePasswordResult(
                status=ChangePasswordStatus.NOT_LOGGED_IN,
                response=CHGP_NOT_LOGGED_IN_RESPONSE,
            )

        user_limit = await self._rate_limiter.check_user(session.username)
        if not user_limit.allowed:
            return ChangePasswordResult(
                status=ChangePasswordStatus.RATE_LIMITED,
                response=CHGP_RATE_LIMITED_RESPONSE,
                retry_after_seconds=user_limit.retry_after_seconds,
            )

        try:
            new_password = validate_new_password(command.new_password)
        except InvalidPasswordError:
            return ChangePasswordResult(
                status=ChangePasswordStatus.INVALID_CREDENTIAL,
                response=CHGP_INVALID_CREDENTIAL_RESPONSE,
            )

        new_password_hash: str | None = None
        sessions_revoked = False
        for _ in range(MAX_PASSWORD_CHANGE_ATTEMPTS):
            record = await self._users.get_auth_record(session.username)
            if record is None:
                return ChangePasswordResult(
                    status=ChangePasswordStatus.UNKNOWN_ACCOUNT,
                    response=CHGP_UNKNOWN_ACCOUNT_RESPONSE,
                )

            old_password_valid = await asyncio.to_thread(
                verify_password,
                command.old_password,
                record.password_hash,
            )
            if not old_password_valid:
                return ChangePasswordResult(
                    status=ChangePasswordStatus.OLD_CREDENTIAL_MISMATCH,
                    response=CHGP_MISMATCH_RESPONSE,
                )
            if is_banned(record.ban):
                return ChangePasswordResult(
                    status=ChangePasswordStatus.BANNED,
                    response=CHGP_BANNED_RESPONSE,
                )

            if new_password_hash is None:
                new_password_hash = await asyncio.to_thread(hash_password, new_password)

            if not sessions_revoked:
                revoke_others = getattr(self._sessions, "revoke_other_sessions", None)
                if callable(revoke_others) and session_token:
                    last_error: Exception | None = None
                    for attempt in range(3):
                        try:
                            await revoke_others(session.username, session_token)
                            last_error = None
                            break
                        except Exception as exc:
                            last_error = exc
                            if attempt < 2:
                                await asyncio.sleep(0.05)
                    if last_error is not None:
                        raise RuntimeError(
                            "failed to revoke other sessions before password change"
                        ) from last_error
                sessions_revoked = True

            updated = await self._users.replace_password_hash(
                session.username,
                new_password_hash,
                expected_password_hash=record.password_hash,
            )
            if updated:
                return ChangePasswordResult(
                    status=ChangePasswordStatus.OK,
                    response=CHGP_OK_RESPONSE,
                )

        return ChangePasswordResult(
            status=ChangePasswordStatus.OLD_CREDENTIAL_MISMATCH,
            response=CHGP_MISMATCH_RESPONSE,
        )
