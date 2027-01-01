"""Balance and history handlers: BALA, UEXI and GTXL."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final

from duco_server.domain.accounts import is_banned
from duco_server.gateway.balance_cache import BalanceCache, format_balance
from duco_server.gateway.protocol import BalanceCommand
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.repos.users import UserRepository

BALANCE_NOT_LOGGED_IN_RESPONSE: Final = "NO,Not logged in"
BALANCE_UNKNOWN_USER_RESPONSE: Final = "NO,This account doesn't exist"
BALANCE_BANNED_RESPONSE: Final = "NO,This account is banned"


class BalanceStatus(StrEnum):
    """Outcome category of a BALA request."""

    OK = "ok"
    NOT_LOGGED_IN = "not_logged_in"
    UNKNOWN_USER = "unknown_user"
    BANNED = "banned"


@dataclass(frozen=True, slots=True)
class BalanceResult:
    """Protocol response and balance returned for a BALA request."""

    status: BalanceStatus
    response: str
    balance: Decimal | None = None

    def __bool__(self) -> bool:
        return self.status is BalanceStatus.OK


class BalanceHandler:
    """Handle BALA using the authenticated session and Redis balance cache."""

    def __init__(
        self,
        *,
        sessions: SessionStore,
        users: UserRepository,
        cache: BalanceCache,
    ) -> None:
        self._sessions = sessions
        self._users = users
        self._cache = cache

    async def handle_balance(
        self,
        command: BalanceCommand,
        *,
        session_token: str | None,
    ) -> BalanceResult:
        """Return the balance of the session user or the explicitly named account."""
        session = await self._sessions.get(session_token or "")
        if session is None:
            return BalanceResult(
                status=BalanceStatus.NOT_LOGGED_IN,
                response=BALANCE_NOT_LOGGED_IN_RESPONSE,
            )

        auth_lookup = getattr(self._users, "get_auth_record", None)
        if callable(auth_lookup):
            auth = await auth_lookup(session.username)
            if auth is not None and is_banned(auth.ban):
                return BalanceResult(
                    status=BalanceStatus.BANNED,
                    response=BALANCE_BANNED_RESPONSE,
                )

        username = command.username or session.username
        cached = await self._cache.get(username)
        if cached is not None:
            return BalanceResult(
                status=BalanceStatus.OK,
                response=format_balance(cached),
                balance=cached,
            )

        balance = await self._users.get_balance(username)
        if balance is None:
            return BalanceResult(
                status=BalanceStatus.UNKNOWN_USER,
                response=BALANCE_UNKNOWN_USER_RESPONSE,
            )

        await self._cache.set(username, balance)
        return BalanceResult(
            status=BalanceStatus.OK,
            response=format_balance(balance),
            balance=balance,
        )
