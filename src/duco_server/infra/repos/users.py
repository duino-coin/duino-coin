"""Users repository."""

import json
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from duco_server.infra.db import Database


@dataclass(frozen=True, slots=True)
class UserAuthRecord:
    """Credential and ban state needed by the login handler."""

    password_hash: str = field(repr=False)
    ban: int


@dataclass(frozen=True, slots=True)
class UserAdminRecord:
    """Account state exposed to the admin CLI and TUI."""

    username: str
    balance: Decimal
    ban: int
    ban_reason: str
    version: int


@dataclass(frozen=True, slots=True)
class BalanceExportRow:
    """Non-zero balance published in the public `balances.json` feed."""

    username: str
    balance: Decimal


@dataclass(frozen=True, slots=True)
class UserApiStats:
    """Aggregated account figures embedded in `api.json`."""

    registered_users: int
    total_balance: Decimal
    richest: tuple[BalanceExportRow, ...]


class CreateUserOutcome(StrEnum):
    """Result of attempting to insert a new user account."""

    CREATED = "created"
    USERNAME_TAKEN = "username_taken"
    EMAIL_TAKEN = "email_taken"


class UserRepository:
    """Parameterized queries for user authentication state."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get_auth_record(self, username: str) -> UserAuthRecord | None:
        """Fetch a user's password hash and ban flag."""
        async with self._database.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT password_hash, ban FROM users WHERE username = $1",
                username,
            )
        if row is None:
            return None
        return UserAuthRecord(
            password_hash=str(row["password_hash"]),
            ban=int(row["ban"]),
        )

    async def create_user(
        self,
        *,
        username: str,
        password_hash: str,
        email: str,
    ) -> CreateUserOutcome:
        """Insert a new user or report which unique field was already taken."""
        async with self._database.acquire() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO users (username, password_hash, email) "
                "VALUES ($1, $2, $3) "
                "ON CONFLICT DO NOTHING "
                "RETURNING username",
                username,
                password_hash,
                email,
            )
            if inserted is not None:
                return CreateUserOutcome.CREATED

            conflict = await connection.fetchrow(
                "SELECT "
                "EXISTS(SELECT 1 FROM users WHERE username = $1) AS username_taken, "
                "EXISTS(SELECT 1 FROM users WHERE email = $2) AS email_taken",
                username,
                email,
            )
        if conflict is None:
            raise RuntimeError("create_user conflict query returned no row")
        if bool(conflict["username_taken"]):
            return CreateUserOutcome.USERNAME_TAKEN
        if bool(conflict["email_taken"]):
            return CreateUserOutcome.EMAIL_TAKEN
        raise RuntimeError("create_user conflict could not be classified")

    async def replace_password_hash(
        self,
        username: str,
        new_password_hash: str,
        *,
        expected_password_hash: str,
    ) -> bool:
        """Atomically replace a password hash only if it still matches the expected one."""
        async with self._database.acquire() as connection:
            updated = await connection.fetchval(
                "UPDATE users "
                "SET password_hash = $1, version = version + 1 "
                "WHERE username = $2 AND password_hash = $3 "
                "RETURNING username",
                new_password_hash,
                username,
                expected_password_hash,
            )
        return updated is not None

    async def user_exists(self, username: str) -> bool:
        """Return whether a username is registered."""
        async with self._database.acquire() as connection:
            exists = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM users WHERE username = $1)",
                username,
            )
        return bool(exists)

    async def get_email(self, username: str) -> str | None:
        """Fetch a user's email address, returning None when missing or unset."""
        async with self._database.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT email FROM users WHERE username = $1",
                username,
            )
        if row is None or row["email"] is None:
            return None
        return str(row["email"])

    async def get_balance(self, username: str) -> Decimal | None:
        """Fetch a user's balance, returning None when the account does not exist."""
        async with self._database.acquire() as connection:
            balance = await connection.fetchval(
                "SELECT balance FROM users WHERE username = $1",
                username,
            )
        if balance is None:
            return None
        return Decimal(str(balance))

    async def list_balances_for_export(self) -> tuple[BalanceExportRow, ...]:
        """Return positive balances ordered richest first for `balances.json`."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT username, balance FROM users "
                "WHERE balance > 0 "
                "ORDER BY balance DESC, username"
            )
        return tuple(
            BalanceExportRow(
                username=str(row["username"]),
                balance=Decimal(str(row["balance"])),
            )
            for row in rows
        )

    async def get_api_stats(self, *, limit: int = 10) -> UserApiStats:
        """Return registered-user count, total balance and richest accounts."""
        if limit <= 0:
            raise ValueError("richest user limit must be positive")
        async with self._database.acquire() as connection:
            totals = await connection.fetchrow(
                "SELECT COUNT(*) AS registered_users, "
                "COALESCE(SUM(balance), 0) AS total_balance "
                "FROM users"
            )
            rows = await connection.fetch(
                "SELECT username, balance FROM users ORDER BY balance DESC, username LIMIT $1",
                limit,
            )
        if totals is None:
            raise RuntimeError("user aggregate query returned no row")
        return UserApiStats(
            registered_users=int(totals["registered_users"]),
            total_balance=Decimal(str(totals["total_balance"])),
            richest=tuple(
                BalanceExportRow(
                    username=str(row["username"]),
                    balance=Decimal(str(row["balance"])),
                )
                for row in rows
            ),
        )

    async def list_banned_usernames(self) -> tuple[str, ...]:
        """Return banned usernames for the public `banned.txt` moderation list."""
        async with self._database.acquire() as connection:
            rows = await connection.fetch(
                "SELECT username FROM users WHERE ban <> 0 ORDER BY username"
            )
        return tuple(str(row["username"]) for row in rows)

    async def get_admin_record(self, username: str) -> UserAdminRecord | None:
        """Fetch balance and moderation state without exposing credentials."""
        async with self._database.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT username, balance, ban, ban_reason, version FROM users WHERE username = $1",
                username,
            )
        if row is None:
            return None
        return UserAdminRecord(
            username=str(row["username"]),
            balance=Decimal(str(row["balance"])),
            ban=int(row["ban"]),
            ban_reason=str(row["ban_reason"]),
            version=int(row["version"]),
        )

    async def set_ban(
        self,
        username: str,
        *,
        banned: bool,
        reason: str,
        actor: str,
    ) -> bool:
        """Set a user's ban flag and append an audit entry in one transaction."""
        reason_value = _validate_ban_reason(reason) if banned else "None"
        actor_value = _validate_audit_actor(actor)
        ban_value = 1 if banned else 0
        action = "ban" if banned else "unban"
        details = json.dumps(
            {"ban": ban_value, "reason": reason_value},
            sort_keys=True,
        )
        async with self._database.transaction() as connection:
            updated = await connection.fetchval(
                "UPDATE users "
                "SET ban = $1, ban_reason = $2, version = version + 1 "
                "WHERE username = $3 "
                "RETURNING username",
                ban_value,
                reason_value,
                username,
            )
            if updated is None:
                return False
            await connection.execute(
                "INSERT INTO audit_log (actor, action, target, details) "
                "VALUES ($1, $2, $3, $4::jsonb)",
                actor_value,
                action,
                username,
                details,
            )
        return True


def _validate_ban_reason(reason: str) -> str:
    value = reason.strip()
    if not value:
        raise ValueError("ban reason must not be empty")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("ban reason must be a single line")
    return value


def _validate_audit_actor(actor: str) -> str:
    value = actor.strip()
    if not value:
        raise ValueError("audit actor must not be empty")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("audit actor must be a single line")
    return value
