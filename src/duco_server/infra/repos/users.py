"""Users repository."""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from duco_server.infra.db import Database


@dataclass(frozen=True, slots=True)
class UserAuthRecord:
    """Credential and ban state needed by the login handler."""

    password_hash: str = field(repr=False)
    ban: int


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
