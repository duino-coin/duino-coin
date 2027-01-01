"""Tests for REGI registration and CHGP password change handlers."""

from dataclasses import dataclass, field

import bcrypt
import pytest

from duco_server.domain.accounts import hash_password, verify_password
from duco_server.gateway.handlers.accounts import (
    CHGP_BANNED_RESPONSE,
    CHGP_INVALID_CREDENTIAL_RESPONSE,
    CHGP_MISMATCH_RESPONSE,
    CHGP_NOT_LOGGED_IN_RESPONSE,
    CHGP_OK_RESPONSE,
    CHGP_RATE_LIMITED_RESPONSE,
    CHGP_UNKNOWN_ACCOUNT_RESPONSE,
    MAX_PASSWORD_CHANGE_ATTEMPTS,
    REGISTER_EMAIL_TAKEN_RESPONSE,
    REGISTER_INVALID_CREDENTIAL_RESPONSE,
    REGISTER_INVALID_EMAIL_RESPONSE,
    REGISTER_INVALID_USERNAME_RESPONSE,
    REGISTER_OK_RESPONSE,
    REGISTER_RATE_LIMITED_RESPONSE,
    REGISTER_USERNAME_TAKEN_RESPONSE,
    AccountHandler,
    ChangePasswordResult,
    ChangePasswordStatus,
    RegisterResult,
    RegisterStatus,
)
from duco_server.gateway.protocol import ChangePasswordCommand, RegisterCommand
from duco_server.gateway.ratelimit import RateLimitResult
from duco_server.gateway.sessions import Session
from duco_server.infra.repos.users import CreateUserOutcome, UserAuthRecord


def _legacy_bcrypt_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")


@dataclass
class FakeUsers:
    """In-memory user repository for registration and password change tests."""

    records: dict[str, UserAuthRecord] = field(default_factory=dict)
    create_outcome: CreateUserOutcome = CreateUserOutcome.CREATED
    created: list[tuple[str, str, str]] = field(default_factory=list)
    updates: list[tuple[str, str, str]] = field(default_factory=list)
    lookup_calls: list[str] = field(default_factory=list)
    replace_results: list[bool] = field(default_factory=list)
    replace_side_effects: list[tuple[str, str]] = field(default_factory=list)

    async def create_user(
        self,
        *,
        username: str,
        password_hash: str,
        email: str,
    ) -> CreateUserOutcome:
        self.created.append((username, password_hash, email))
        if self.create_outcome is CreateUserOutcome.CREATED:
            self.records[username] = UserAuthRecord(password_hash=password_hash, ban=0)
        return self.create_outcome

    async def get_auth_record(self, username: str) -> UserAuthRecord | None:
        self.lookup_calls.append(username)
        return self.records.get(username)

    async def replace_password_hash(
        self,
        username: str,
        new_password_hash: str,
        *,
        expected_password_hash: str,
    ) -> bool:
        self.updates.append((username, new_password_hash, expected_password_hash))
        result = self.replace_results.pop(0) if self.replace_results else True
        if self.replace_side_effects:
            side_username, side_hash = self.replace_side_effects.pop(0)
            record = self.records[side_username]
            self.records[side_username] = UserAuthRecord(
                password_hash=side_hash,
                ban=record.ban,
            )
        if not result:
            return False
        record = self.records.get(username)
        if record is None or record.password_hash != expected_password_hash:
            return False
        self.records[username] = UserAuthRecord(
            password_hash=new_password_hash,
            ban=record.ban,
        )
        return True


@dataclass
class FakeSessions:
    """Session store fake mapping tokens to usernames."""

    tokens: dict[str, str] = field(default_factory=lambda: {"token-alice": "alice"})
    calls: list[str] = field(default_factory=list)
    revoked_others: list[tuple[str, str]] = field(default_factory=list)

    async def get(self, token: str) -> Session | None:
        self.calls.append(token)
        username = self.tokens.get(token)
        return Session(username=username) if username is not None else None

    async def revoke_other_sessions(self, username: str, keep_token: str) -> int:
        self.revoked_others.append((username, keep_token))
        return 1


@dataclass
class FakeRateLimiter:
    """Rate limiter fake returning queued results."""

    ip_results: list[RateLimitResult] = field(
        default_factory=lambda: [RateLimitResult(True, 59, 0)]
    )
    user_results: list[RateLimitResult] = field(
        default_factory=lambda: [RateLimitResult(True, 29, 0)]
    )
    ip_checks: list[str] = field(default_factory=list)
    user_checks: list[str] = field(default_factory=list)

    async def check_ip(self, ip_addr: str, *, cost: int = 1) -> RateLimitResult:
        del cost
        self.ip_checks.append(ip_addr)
        return self.ip_results.pop(0)

    async def check_user(self, username: str, *, cost: int = 1) -> RateLimitResult:
        del cost
        self.user_checks.append(username)
        return self.user_results.pop(0)


def _handler(
    *,
    users: FakeUsers | None = None,
    sessions: FakeSessions | None = None,
    rate_limiter: FakeRateLimiter | None = None,
) -> tuple[AccountHandler, FakeUsers, FakeSessions, FakeRateLimiter]:
    user_repo = users or FakeUsers()
    session_store = sessions or FakeSessions()
    limiter = rate_limiter or FakeRateLimiter()
    handler = AccountHandler(
        users=user_repo,  # type: ignore[arg-type]
        sessions=session_store,  # type: ignore[arg-type]
        rate_limiter=limiter,  # type: ignore[arg-type]
    )
    return handler, user_repo, session_store, limiter


async def test_register_creates_user_with_normalized_email_and_argon2_hash() -> None:
    handler, users, _, limiter = _handler()

    result = await handler.handle_register(
        RegisterCommand(
            username="alice",
            password="secret123",
            email="Alice@Example.COM",
        ),
        ip_addr="127.0.0.1",
    )

    assert result == RegisterResult(
        status=RegisterStatus.OK,
        response=REGISTER_OK_RESPONSE,
    )
    assert bool(result) is True
    assert limiter.ip_checks == ["127.0.0.1"]
    assert limiter.user_checks == []
    assert len(users.created) == 1
    username, password_hash, email = users.created[0]
    assert username == "alice"
    assert email == "alice@example.com"
    assert password_hash.startswith("$argon2id$")
    assert verify_password("secret123", password_hash) is True


async def test_register_rate_limit_short_circuits_validation_and_insert() -> None:
    limiter = FakeRateLimiter(ip_results=[RateLimitResult(False, 0, 9)])
    handler, users, _, _ = _handler(rate_limiter=limiter)
    command = RegisterCommand(
        username="alice",
        password="secret",
        email="alice@example.com",
    )

    result = await handler.handle_register(command, ip_addr="127.0.0.1")

    assert result == RegisterResult(
        status=RegisterStatus.RATE_LIMITED,
        response=REGISTER_RATE_LIMITED_RESPONSE,
        retry_after_seconds=9,
    )
    assert bool(result) is False
    assert users.created == []


@pytest.mark.parametrize(
    ("command", "expected_status", "expected_response"),
    [
        (
            RegisterCommand(username="bad name", password="secret", email="a@example.com"),
            RegisterStatus.INVALID_USERNAME,
            REGISTER_INVALID_USERNAME_RESPONSE,
        ),
        (
            RegisterCommand(username="alice", password="", email="a@example.com"),
            RegisterStatus.INVALID_CREDENTIAL,
            REGISTER_INVALID_CREDENTIAL_RESPONSE,
        ),
        (
            RegisterCommand(username="alice", password="secret123", email="not-an-email"),
            RegisterStatus.INVALID_EMAIL,
            REGISTER_INVALID_EMAIL_RESPONSE,
        ),
    ],
)
async def test_register_validates_domain_fields_before_hashing_or_inserting(
    command: RegisterCommand,
    expected_status: RegisterStatus,
    expected_response: str,
) -> None:
    handler, users, _, _ = _handler()

    result = await handler.handle_register(command, ip_addr="127.0.0.1")

    assert result == RegisterResult(status=expected_status, response=expected_response)
    assert users.created == []


@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_response"),
    [
        (
            CreateUserOutcome.USERNAME_TAKEN,
            RegisterStatus.USERNAME_TAKEN,
            REGISTER_USERNAME_TAKEN_RESPONSE,
        ),
        (
            CreateUserOutcome.EMAIL_TAKEN,
            RegisterStatus.EMAIL_TAKEN,
            REGISTER_EMAIL_TAKEN_RESPONSE,
        ),
    ],
)
async def test_register_maps_duplicate_conflicts(
    outcome: CreateUserOutcome,
    expected_status: RegisterStatus,
    expected_response: str,
) -> None:
    users = FakeUsers(create_outcome=outcome)
    handler, _, _, _ = _handler(users=users)

    result = await handler.handle_register(
        RegisterCommand(username="alice", password="secret123", email="alice@example.com"),
        ip_addr="127.0.0.1",
    )

    assert result == RegisterResult(status=expected_status, response=expected_response)
    assert bool(result) is False


async def test_change_password_requires_valid_session() -> None:
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")
    handler, users, sessions, limiter = _handler()

    missing = await handler.handle_change_password(command, session_token=None)
    assert missing == ChangePasswordResult(
        status=ChangePasswordStatus.NOT_LOGGED_IN,
        response=CHGP_NOT_LOGGED_IN_RESPONSE,
    )
    assert bool(missing) is False

    invalid = await handler.handle_change_password(command, session_token="unknown")
    assert invalid.status is ChangePasswordStatus.NOT_LOGGED_IN
    assert sessions.calls == ["", "unknown"]
    assert limiter.user_checks == []
    assert users.lookup_calls == []
    assert users.updates == []


async def test_change_password_replaces_verified_hash_with_argon2id() -> None:
    old_hash = _legacy_bcrypt_hash("old-secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=old_hash, ban=0)})
    handler, _, sessions, limiter = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.OK,
        response=CHGP_OK_RESPONSE,
    )
    assert bool(result) is True
    assert limiter.user_checks == ["alice"]
    assert len(users.updates) == 1
    username, new_hash, expected_hash = users.updates[0]
    assert username == "alice"
    assert expected_hash == old_hash
    assert new_hash.startswith("$argon2id$")
    assert verify_password("new-secret", new_hash) is True
    assert verify_password("old-secret", new_hash) is False
    assert users.records["alice"].password_hash == new_hash
    assert sessions.revoked_others == [("alice", "token-alice")]


async def test_change_password_rejects_wrong_old_password_without_update() -> None:
    old_hash = hash_password("old-secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=old_hash, ban=0)})
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="wrong-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.OLD_CREDENTIAL_MISMATCH,
        response=CHGP_MISMATCH_RESPONSE,
    )
    assert bool(result) is False
    assert users.updates == []
    assert users.records["alice"].password_hash == old_hash


async def test_change_password_rejects_banned_user_without_update() -> None:
    old_hash = hash_password("old-secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=old_hash, ban=1)})
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.BANNED,
        response=CHGP_BANNED_RESPONSE,
    )
    assert users.updates == []


async def test_change_password_reports_missing_account() -> None:
    users = FakeUsers()
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.UNKNOWN_ACCOUNT,
        response=CHGP_UNKNOWN_ACCOUNT_RESPONSE,
    )
    assert users.updates == []


async def test_change_password_validates_new_password() -> None:
    users = FakeUsers()
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.INVALID_CREDENTIAL,
        response=CHGP_INVALID_CREDENTIAL_RESPONSE,
    )
    assert users.lookup_calls == []
    assert users.updates == []


async def test_change_password_rate_limit_short_circuits_lookup() -> None:
    limiter = FakeRateLimiter(user_results=[RateLimitResult(False, 0, 4)])
    handler, users, _, _ = _handler(rate_limiter=limiter)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.RATE_LIMITED,
        response=CHGP_RATE_LIMITED_RESPONSE,
        retry_after_seconds=4,
    )
    assert users.lookup_calls == []
    assert users.updates == []


async def test_change_password_retries_cas_race_after_concurrent_hash_migration() -> None:
    old_hash = _legacy_bcrypt_hash("old-secret")
    migrated_hash = hash_password("old-secret")
    users = FakeUsers(
        records={"alice": UserAuthRecord(password_hash=old_hash, ban=0)},
        replace_results=[False, True],
        replace_side_effects=[("alice", migrated_hash)],
    )
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result.status is ChangePasswordStatus.OK
    assert users.lookup_calls == ["alice", "alice"]
    assert len(users.updates) == 2
    assert users.updates[0][2] == old_hash
    assert users.updates[1][2] == migrated_hash
    assert verify_password("new-secret", users.records["alice"].password_hash) is True


async def test_change_password_stops_when_concurrent_change_wins_race() -> None:
    old_hash = hash_password("old-secret")
    concurrent_hash = hash_password("other-secret")
    users = FakeUsers(
        records={"alice": UserAuthRecord(password_hash=old_hash, ban=0)},
        replace_results=[False],
        replace_side_effects=[("alice", concurrent_hash)],
    )
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result == ChangePasswordResult(
        status=ChangePasswordStatus.OLD_CREDENTIAL_MISMATCH,
        response=CHGP_MISMATCH_RESPONSE,
    )
    assert len(users.updates) == 1
    assert users.records["alice"].password_hash == concurrent_hash


async def test_change_password_returns_mismatch_after_exhausting_cas_attempts() -> None:
    old_hash = hash_password("old-secret")
    users = FakeUsers(
        records={"alice": UserAuthRecord(password_hash=old_hash, ban=0)},
        replace_results=[False] * MAX_PASSWORD_CHANGE_ATTEMPTS,
    )
    handler, _, _, _ = _handler(users=users)
    command = ChangePasswordCommand(old_password="old-secret", new_password="new-secret")

    result = await handler.handle_change_password(command, session_token="token-alice")

    assert result.status is ChangePasswordStatus.OLD_CREDENTIAL_MISMATCH
    assert len(users.updates) == MAX_PASSWORD_CHANGE_ATTEMPTS
    assert users.records["alice"].password_hash == old_hash
