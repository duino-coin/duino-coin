"""Shared operations for the admin CLI and TUI."""

from dataclasses import dataclass
from decimal import Decimal

from duco_server.domain.accounts import validate_username
from duco_server.domain.pools import (
    build_pool_registration_request,
    validate_pool_identifier,
)
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.repos.pools import (
    PoolRegistrationOutcome,
    PoolsRepository,
    PoolSummary,
)
from duco_server.infra.repos.users import UserAdminRecord, UserRepository


@dataclass(frozen=True, slots=True)
class AccountOverview:
    """Account state shown in the TUI, including live session index size."""

    record: UserAdminRecord
    indexed_sessions: int


@dataclass(frozen=True, slots=True)
class BanActionResult:
    """Outcome of a ban change, including sessions revoked for live sync."""

    updated: bool
    revoked_sessions: int = 0


class AdminService:
    """Moderation and inspection operations shared with the live server state."""

    def __init__(
        self,
        *,
        users: UserRepository,
        pools: PoolsRepository,
        sessions: SessionStore,
    ) -> None:
        self._users = users
        self._pools = pools
        self._sessions = sessions

    async def get_account(self, username: str) -> AccountOverview | None:
        """Load an account and its live indexed session count."""
        validated = validate_username(username)
        record = await self._users.get_admin_record(validated)
        if record is None:
            return None
        indexed_sessions = await self._sessions.count_user_sessions(validated)
        return AccountOverview(record=record, indexed_sessions=indexed_sessions)

    async def ban_account(
        self,
        username: str,
        *,
        reason: str,
        actor: str = "admin-tui",
    ) -> BanActionResult:
        """Ban an account and revoke its sessions so the live gateway rejects it."""
        validated = validate_username(username)
        updated = await self._users.set_ban(
            validated,
            banned=True,
            reason=reason,
            actor=actor,
        )
        if not updated:
            return BanActionResult(updated=False)
        revoked = await self._sessions.revoke_user_sessions(validated)
        return BanActionResult(updated=True, revoked_sessions=revoked)

    async def unban_account(
        self,
        username: str,
        *,
        actor: str = "admin-tui",
    ) -> bool:
        """Clear a user's ban flag."""
        validated = validate_username(username)
        return await self._users.set_ban(
            validated,
            banned=False,
            reason="None",
            actor=actor,
        )

    async def disconnect_user(self, username: str) -> int:
        """Revoke every indexed session for a username, returning the count."""
        validated = validate_username(username)
        return await self._sessions.revoke_user_sessions(validated)

    async def list_pools(self) -> tuple[PoolSummary, ...]:
        """Return current pool state from PostgreSQL."""
        return await self._pools.list_pools()

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool = False,
    ) -> PoolRegistrationOutcome:
        """Validate and register a pool in the live pool list."""
        request = build_pool_registration_request(
            identifier=identifier,
            name=name,
            host=host,
            port=port,
            hidden=hidden,
        )
        return await self._pools.add_pool(
            identifier=request.identifier,
            name=request.name,
            host=request.host,
            port=request.port,
            hidden=request.hidden,
        )

    async def remove_pool(self, identifier: str) -> bool:
        """Validate and delete a pool from the live pool list."""
        validated = validate_pool_identifier(identifier)
        return await self._pools.remove_pool(validated)


def format_amount(value: Decimal) -> str:
    """Format a NUMERIC balance without scientific notation or trailing zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
