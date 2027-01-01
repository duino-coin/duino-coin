"""Tests for the LOGI authentication handler and legacy hash migration."""

from dataclasses import dataclass, field

import bcrypt
from pydantic import SecretStr

from duco_server.domain.accounts import hash_password, verify_password
from duco_server.gateway.handlers.auth import (
    DISCONNECT_DISABLED_RESPONSE,
    DISCONNECT_INVALID_AUTH_RESPONSE,
    LOGIN_BANNED_RESPONSE,
    LOGIN_INVALID_RESPONSE,
    LOGIN_OK_RESPONSE,
    LOGIN_RATE_LIMITED_RESPONSE,
    LOGIN_UNKNOWN_USER_RESPONSE,
    AuthHandler,
    DisconnectResult,
    DisconnectStatus,
    LoginResult,
    LoginStatus,
)
from duco_server.gateway.protocol import DisconnectCommand, LoginCommand
from duco_server.gateway.ratelimit import RateLimitResult
from duco_server.infra.repos.users import UserAuthRecord


def _legacy_bcrypt_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("ascii")


@dataclass
class FakeUsers:
    """In-memory user repository capturing password hash updates."""

    records: dict[str, UserAuthRecord] = field(default_factory=dict)
    updates: list[tuple[str, str, str]] = field(default_factory=list)
    lookup_calls: list[str] = field(default_factory=list)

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
    """Session store fake capturing created and revoked tokens."""

    created: list[str] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    revoked_users: list[str] = field(default_factory=list)
    revoke_user_count: int = 2

    async def create(self, username: str) -> str:
        self.created.append(username)
        return f"token-{username}"

    async def revoke(self, token: str) -> bool:
        self.revoked.append(token)
        return True

    async def revoke_user_sessions(self, username: str) -> int:
        self.revoked_users.append(username)
        return self.revoke_user_count


@dataclass
class FakeRateLimiter:
    """Rate limiter fake returning configured results."""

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
    users: FakeUsers,
    sessions: FakeSessions | None = None,
    rate_limiter: FakeRateLimiter | None = None,
    admin_password: str | None = None,
) -> tuple[AuthHandler, FakeSessions, FakeRateLimiter]:
    session_store = sessions or FakeSessions()
    limiter = rate_limiter or FakeRateLimiter()
    handler = AuthHandler(
        users=users,  # type: ignore[arg-type]
        sessions=session_store,  # type: ignore[arg-type]
        rate_limiter=limiter,  # type: ignore[arg-type]
        admin_password=SecretStr(admin_password) if admin_password is not None else None,
    )
    return handler, session_store, limiter


async def test_legacy_bcrypt_login_migrates_hash_and_creates_session() -> None:
    legacy_hash = _legacy_bcrypt_hash("old-secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=legacy_hash, ban=0)})
    handler, sessions, limiter = _handler(users=users)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="old-secret"),
        ip_addr="127.0.0.1",
    )

    assert result == LoginResult(
        status=LoginStatus.OK,
        response=LOGIN_OK_RESPONSE,
        token="token-alice",
    )
    assert bool(result) is True
    assert limiter.ip_checks == ["127.0.0.1"]
    assert limiter.user_checks == ["alice"]
    assert sessions.created == ["alice"]
    assert len(users.updates) == 1
    username, new_hash, expected_hash = users.updates[0]
    assert username == "alice"
    assert expected_hash == legacy_hash
    assert new_hash.startswith("$argon2id$")
    assert verify_password("old-secret", new_hash) is True
    assert users.records["alice"].password_hash == new_hash


async def test_argon2_login_does_not_update_hash() -> None:
    current_hash = hash_password("secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=current_hash, ban=0)})
    handler, sessions, _ = _handler(users=users)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="secret"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.OK
    assert result.token == "token-alice"
    assert users.updates == []
    assert sessions.created == ["alice"]


async def test_wrong_password_on_legacy_hash_does_not_update_or_create_session() -> None:
    legacy_hash = _legacy_bcrypt_hash("old-secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=legacy_hash, ban=0)})
    handler, sessions, _ = _handler(users=users)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="wrong-secret"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.INVALID_CREDENTIALS
    assert result.response == LOGIN_INVALID_RESPONSE
    assert result.token is None
    assert bool(result) is False
    assert users.updates == []
    assert sessions.created == []
    assert users.records["alice"].password_hash == legacy_hash


async def test_unknown_user_and_wrong_password_share_response() -> None:
    assert LOGIN_UNKNOWN_USER_RESPONSE == LOGIN_INVALID_RESPONSE


async def test_unknown_user_does_not_update_or_create_session() -> None:
    users = FakeUsers()
    handler, sessions, _ = _handler(users=users)

    result = await handler.handle_login(
        LoginCommand(username="missing", password="secret"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.UNKNOWN_USER
    assert result.response == LOGIN_UNKNOWN_USER_RESPONSE
    assert result.token is None
    assert users.updates == []
    assert sessions.created == []


async def test_banned_user_does_not_update_or_create_session() -> None:
    legacy_hash = _legacy_bcrypt_hash("old-secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=legacy_hash, ban=1)})
    handler, sessions, _ = _handler(users=users)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="old-secret"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.BANNED
    assert result.response == LOGIN_BANNED_RESPONSE
    assert result.token is None
    assert users.updates == []
    assert sessions.created == []


async def test_banned_user_with_wrong_password_gets_invalid_credentials() -> None:
    current_hash = hash_password("secret")
    users = FakeUsers(records={"alice": UserAuthRecord(password_hash=current_hash, ban=1)})
    handler, _, _ = _handler(users=users)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="wrong"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.INVALID_CREDENTIALS


async def test_ip_rate_limit_short_circuits_lookup() -> None:
    users = FakeUsers()
    limiter = FakeRateLimiter(ip_results=[RateLimitResult(False, 0, 7)])
    handler, sessions, _ = _handler(users=users, rate_limiter=limiter)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="secret"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.RATE_LIMITED
    assert result.response == LOGIN_RATE_LIMITED_RESPONSE
    assert result.retry_after_seconds == 7
    assert users.lookup_calls == []
    assert limiter.user_checks == []
    assert sessions.created == []


async def test_user_rate_limit_short_circuits_lookup() -> None:
    users = FakeUsers()
    limiter = FakeRateLimiter(user_results=[RateLimitResult(False, 0, 3)])
    handler, sessions, _ = _handler(users=users, rate_limiter=limiter)

    result = await handler.handle_login(
        LoginCommand(username="alice", password="secret"),
        ip_addr="127.0.0.1",
    )

    assert result.status is LoginStatus.RATE_LIMITED
    assert result.retry_after_seconds == 3
    assert limiter.ip_checks == ["127.0.0.1"]
    assert limiter.user_checks == ["alice"]
    assert users.lookup_calls == []
    assert sessions.created == []


def test_login_result_repr_hides_token() -> None:
    result = LoginResult(status=LoginStatus.OK, response=LOGIN_OK_RESPONSE, token="secret-token")
    assert "secret-token" not in repr(result)


async def test_revoke_session_delegates_to_session_store() -> None:
    users = FakeUsers()
    handler, sessions, _ = _handler(users=users)

    assert await handler.revoke_session("token-alice") is True
    assert sessions.revoked == ["token-alice"]


async def test_disconnect_is_disabled_without_admin_secret() -> None:
    handler, sessions, limiter = _handler(users=FakeUsers())
    command = DisconnectCommand(username="alice", password="admin-secret")

    result = await handler.handle_disconnect(command, ip_addr="127.0.0.1")

    assert result == DisconnectResult(
        status=DisconnectStatus.DISABLED,
        response=DISCONNECT_DISABLED_RESPONSE,
    )
    assert bool(result) is False
    assert limiter.ip_checks == []
    assert sessions.revoked_users == []


async def test_disconnect_rejects_wrong_admin_secret() -> None:
    handler, sessions, limiter = _handler(
        users=FakeUsers(),
        admin_password="admin-secret",
    )
    command = DisconnectCommand(username="alice", password="wrong")

    result = await handler.handle_disconnect(command, ip_addr="127.0.0.1")

    assert result == DisconnectResult(
        status=DisconnectStatus.INVALID_AUTH,
        response=DISCONNECT_INVALID_AUTH_RESPONSE,
    )
    assert limiter.ip_checks == ["127.0.0.1"]
    assert sessions.revoked_users == []


async def test_disconnect_is_rate_limited_before_secret_check() -> None:
    limiter = FakeRateLimiter(ip_results=[RateLimitResult(False, 0, 5)])
    handler, sessions, _ = _handler(
        users=FakeUsers(),
        rate_limiter=limiter,
        admin_password="admin-secret",
    )
    command = DisconnectCommand(username="alice", password="wrong")

    result = await handler.handle_disconnect(command, ip_addr="127.0.0.1")

    assert result.status is DisconnectStatus.RATE_LIMITED
    assert result.response == LOGIN_RATE_LIMITED_RESPONSE
    assert result.retry_after_seconds == 5
    assert sessions.revoked_users == []


async def test_disconnect_revokes_all_user_sessions() -> None:
    sessions = FakeSessions(revoke_user_count=3)
    handler, _, limiter = _handler(
        users=FakeUsers(),
        sessions=sessions,
        admin_password="admin-secret",
    )
    command = DisconnectCommand(username="alice", password="admin-secret")

    result = await handler.handle_disconnect(command, ip_addr="127.0.0.1")

    assert result == DisconnectResult(
        status=DisconnectStatus.OK,
        response="OK,Added alice to disconnect list",
        revoked_sessions=3,
    )
    assert bool(result) is True
    assert limiter.ip_checks == ["127.0.0.1"]
    assert sessions.revoked_users == ["alice"]
