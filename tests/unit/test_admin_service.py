"""Tests for the shared admin service used by CLI/TUI."""

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

import pytest

from duco_server.domain.accounts import InvalidUsernameError
from duco_server.domain.pools import InvalidPoolIdentifierError, InvalidPoolPortError
from duco_server.infra.repos.pools import PoolRegistrationOutcome, PoolSummary
from duco_server.infra.repos.users import UserAdminRecord
from duco_server.workers.admin_service import (
    AccountOverview,
    AdminService,
    BanActionResult,
    format_amount,
)


@dataclass
class FakeUsers:
    """User repository fake with mutable admin records."""

    records: dict[str, UserAdminRecord] = field(default_factory=dict)
    set_ban_result: bool = True
    set_ban_calls: list[dict[str, Any]] = field(default_factory=list)

    async def get_admin_record(self, username: str) -> UserAdminRecord | None:
        return self.records.get(username)

    async def set_ban(
        self,
        username: str,
        *,
        banned: bool,
        reason: str,
        actor: str,
    ) -> bool:
        self.set_ban_calls.append(
            {
                "username": username,
                "banned": banned,
                "reason": reason,
                "actor": actor,
            }
        )
        if not self.set_ban_result or username not in self.records:
            return False
        record = self.records[username]
        self.records[username] = replace(
            record,
            ban=1 if banned else 0,
            ban_reason=reason if banned else "None",
            version=record.version + 1,
        )
        return True


@dataclass
class FakeSessions:
    """Session store fake with per-user indexed session counts."""

    counts: dict[str, int] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    count_calls: list[str] = field(default_factory=list)

    async def count_user_sessions(self, username: str) -> int:
        self.count_calls.append(username)
        return self.counts.get(username, 0)

    async def revoke_user_sessions(self, username: str) -> int:
        self.revoked.append(username)
        return self.counts.pop(username, 0)


@dataclass
class FakePools:
    """Pools repository fake returning configured summaries."""

    summaries: tuple[PoolSummary, ...] = ()
    add_outcome: PoolRegistrationOutcome = PoolRegistrationOutcome.CREATED
    remove_result: bool = True
    list_calls: int = 0
    add_calls: list[dict[str, Any]] = field(default_factory=list)
    remove_calls: list[str] = field(default_factory=list)

    async def list_pools(self) -> tuple[PoolSummary, ...]:
        self.list_calls += 1
        return self.summaries

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool,
        secret_hash: str | None = None,
    ) -> PoolRegistrationOutcome:
        self.add_calls.append(
            {
                "identifier": identifier,
                "name": name,
                "host": host,
                "port": port,
                "hidden": hidden,
                "secret_hash": secret_hash,
            }
        )
        return self.add_outcome

    async def remove_pool(self, identifier: str) -> bool:
        self.remove_calls.append(identifier)
        return self.remove_result


def _service(
    *,
    users: FakeUsers | None = None,
    sessions: FakeSessions | None = None,
    pools: FakePools | None = None,
) -> tuple[AdminService, FakeUsers, FakeSessions, FakePools]:
    user_repo = users or FakeUsers()
    session_store = sessions or FakeSessions()
    pool_repo = pools or FakePools()
    service = AdminService(
        users=user_repo,  # type: ignore[arg-type]
        pools=pool_repo,  # type: ignore[arg-type]
        sessions=session_store,  # type: ignore[arg-type]
    )
    return service, user_repo, session_store, pool_repo


async def test_get_account_combines_record_and_live_session_count() -> None:
    record = UserAdminRecord(
        username="alice",
        balance=Decimal("12.5000000000"),
        ban=0,
        ban_reason="None",
        version=2,
    )
    users = FakeUsers(records={"alice": record})
    sessions = FakeSessions(counts={"alice": 3})
    service, _, _, _ = _service(users=users, sessions=sessions)

    overview = await service.get_account("alice")

    assert overview == AccountOverview(record=record, indexed_sessions=3)
    assert sessions.count_calls == ["alice"]


async def test_get_account_returns_none_and_validates_username() -> None:
    service, _, sessions, _ = _service()

    assert await service.get_account("missing") is None
    assert sessions.count_calls == []
    with pytest.raises(InvalidUsernameError):
        await service.get_account("bad name")


async def test_ban_account_revokes_live_sessions() -> None:
    record = UserAdminRecord(
        username="alice",
        balance=Decimal("1"),
        ban=0,
        ban_reason="None",
        version=0,
    )
    users = FakeUsers(records={"alice": record})
    sessions = FakeSessions(counts={"alice": 2})
    service, _, _, _ = _service(users=users, sessions=sessions)

    result = await service.ban_account("alice", reason="multi-account", actor="mod")

    assert result == BanActionResult(updated=True, revoked_sessions=2)
    assert users.set_ban_calls == [
        {
            "username": "alice",
            "banned": True,
            "reason": "multi-account",
            "actor": "mod",
        }
    ]
    assert sessions.revoked == ["alice"]


async def test_ban_missing_account_still_revokes_before_checking_user() -> None:
    users = FakeUsers(set_ban_result=False)
    sessions = FakeSessions(counts={"alice": 2})
    service, _, _, _ = _service(users=users, sessions=sessions)

    result = await service.ban_account("alice", reason="abuse")

    assert result == BanActionResult(updated=False)
    assert sessions.revoked == ["alice"]


async def test_unban_account_updates_without_revoking_sessions() -> None:
    record = UserAdminRecord(
        username="alice",
        balance=Decimal("1"),
        ban=1,
        ban_reason="abuse",
        version=1,
    )
    users = FakeUsers(records={"alice": record})
    sessions = FakeSessions(counts={"alice": 2})
    service, _, _, _ = _service(users=users, sessions=sessions)

    updated = await service.unban_account("alice", actor="mod")

    assert updated is True
    assert users.set_ban_calls == [
        {
            "username": "alice",
            "banned": False,
            "reason": "None",
            "actor": "mod",
        }
    ]
    assert sessions.revoked == []


async def test_disconnect_user_revokes_indexed_sessions() -> None:
    sessions = FakeSessions(counts={"alice": 4})
    service, _, _, _ = _service(sessions=sessions)

    revoked = await service.disconnect_user("alice")

    assert revoked == 4
    assert sessions.revoked == ["alice"]


async def test_list_pools_delegates_to_repository() -> None:
    pools = FakePools()
    service, _, _, _ = _service(pools=pools)

    assert await service.list_pools() == ()
    assert pools.list_calls == 1


async def test_add_pool_validates_and_delegates() -> None:
    pools = FakePools()
    service, _, _, _ = _service(pools=pools)

    result = await service.add_pool(
        identifier="pool-1",
        name=" Pool One ",
        host=" pool.example ",
        port=2811,
        hidden=True,
    )

    assert result.outcome is PoolRegistrationOutcome.CREATED
    assert result.secret is not None
    assert pools.add_calls == [
        {
            "identifier": "pool-1",
            "name": "Pool One",
            "host": "pool.example",
            "port": 2811,
            "hidden": True,
            "secret_hash": pools.add_calls[0]["secret_hash"],
        }
    ]
    assert str(pools.add_calls[0]["secret_hash"]).startswith("sha256$")

    with pytest.raises(InvalidPoolPortError):
        await service.add_pool(
            identifier="pool-2",
            name="Pool Two",
            host="pool.example",
            port=0,
        )


async def test_remove_pool_validates_and_delegates() -> None:
    pools = FakePools(remove_result=False)
    service, _, _, _ = _service(pools=pools)

    assert await service.remove_pool("pool-1") is False
    assert pools.remove_calls == ["pool-1"]

    with pytest.raises(InvalidPoolIdentifierError):
        await service.remove_pool("bad id")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0"), "0"),
        (Decimal("12.5000000000"), "12.5"),
        (Decimal("100.0000000000"), "100"),
    ],
)
def test_format_amount_trims_trailing_zeros(value: Decimal, expected: str) -> None:
    assert format_amount(value) == expected
