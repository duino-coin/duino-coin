"""Account query and transaction history handlers: UEXI and GTXL."""

import re
from datetime import UTC, datetime
from typing import Final

from duco_server.gateway.protocol import TransactionsCommand, UserExistsCommand
from duco_server.infra.repos.transactions import TransactionRecord, TransactionRepository
from duco_server.infra.repos.users import UserRepository

USER_EXISTS_RESPONSE: Final = "OK,User is registered"
USER_MISSING_RESPONSE: Final = "NO,User is not registered"
_MEMO_SANITIZE_RE: Final = re.compile(r"[^A-Za-z0-9 .-:!#_+-]+")


class HistoryHandler:
    """Handle username checks and legacy transaction history responses."""

    def __init__(
        self,
        *,
        users: UserRepository,
        transactions: TransactionRepository,
    ) -> None:
        self._users = users
        self._transactions = transactions

    async def handle_user_exists(self, command: UserExistsCommand) -> str:
        """Return the legacy UEXI registration status response."""
        if await self._users.user_exists(command.username):
            return USER_EXISTS_RESPONSE
        return USER_MISSING_RESPONSE

    async def handle_transactions(self, command: TransactionsCommand) -> str:
        """Return recent transactions in the legacy Python-dict string format."""
        records = await self._transactions.get_recent_for_user(
            command.username,
            command.limit,
        )
        payload = {str(index): _legacy_transaction(record) for index, record in enumerate(records)}
        return str(payload)


def _legacy_transaction(record: TransactionRecord) -> dict[str, object]:
    date_text, time_text = _format_timestamp(record.ts)
    return {
        "Date": date_text,
        "Time": time_text,
        "Sender": record.username,
        "Recipient": record.recipient or "",
        "Amount": float(abs(record.delta)),
        "Hash": record.tx_hash or "",
        "Memo": _MEMO_SANITIZE_RE.sub(" ", record.memo or ""),
    }


def _format_timestamp(value: datetime) -> tuple[str, str]:
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value.strftime("%d/%m/%Y"), value.strftime("%H:%M:%S")
