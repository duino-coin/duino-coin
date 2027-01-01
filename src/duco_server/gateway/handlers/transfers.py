"""Transfer handler: SEND with atomic repository execution and cache invalidation."""

import logging
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Final

from duco_server.domain.accounts import InvalidUsernameError
from duco_server.domain.transactions import (
    InvalidTransferAmountError,
    InvalidTransferMemoError,
    SelfTransferError,
    build_transfer_request,
)
from duco_server.gateway.balance_cache import BalanceCache
from duco_server.gateway.protocol import SendCommand
from duco_server.gateway.ratelimit import DEFAULT_SEND_POLICY, RateLimiter
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.repos.transactions import (
    TransactionRepository,
    TransferOutcomeStatus,
)

logger = logging.getLogger(__name__)

SEND_NOT_LOGGED_IN_RESPONSE: Final = "NO,Not logged in"
SEND_INVALID_AMOUNT_RESPONSE: Final = "NO,Incorrect amount"
SEND_INVALID_RECIPIENT_RESPONSE: Final = "NO,Invalid characters in usernames"
SEND_INVALID_MEMO_RESPONSE: Final = "NO,Invalid request"
SEND_SELF_TRANSFER_RESPONSE: Final = "NO,You're sending funds to yourself"
SEND_SENDER_NOT_FOUND_RESPONSE: Final = "NO,Sender doesn't exist"
SEND_RECIPIENT_NOT_FOUND_RESPONSE: Final = "NO,Recipient doesn't exist"
SEND_INSUFFICIENT_FUNDS_RESPONSE: Final = "NO,Incorrect amount"
SEND_BANNED_RESPONSE: Final = "NO,This account is banned"
SEND_RATE_LIMITED_RESPONSE: Final = "NO,Too many attempts, try again later"
SEND_SUCCESS_PREFIX: Final = "OK,Successfully transferred funds"


class SendStatus(StrEnum):
    """Outcome category of a SEND request."""

    OK = "ok"
    NOT_LOGGED_IN = "not_logged_in"
    INVALID_AMOUNT = "invalid_amount"
    INVALID_RECIPIENT = "invalid_recipient"
    INVALID_MEMO = "invalid_memo"
    SELF_TRANSFER = "self_transfer"
    SENDER_NOT_FOUND = "sender_not_found"
    RECIPIENT_NOT_FOUND = "recipient_not_found"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    BANNED = "banned"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True, slots=True)
class SendResult:
    """Protocol response and transaction reference for a SEND request."""

    status: SendStatus
    response: str
    tx_hash: str | None = None

    def __bool__(self) -> bool:
        return self.status is SendStatus.OK


class SendHandler:
    """Handle SEND using an authenticated session and an atomic PostgreSQL transfer."""

    def __init__(
        self,
        *,
        sessions: SessionStore,
        transactions: TransactionRepository,
        balances: BalanceCache,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self._sessions = sessions
        self._transactions = transactions
        self._balances = balances
        self._rate_limiter = rate_limiter

    async def handle_send(
        self,
        command: SendCommand,
        *,
        session_token: str | None,
        ip_addr: str | None = None,
    ) -> SendResult:
        """Validate the session and transfer request, execute it and evict cached balances."""
        session = await self._sessions.get(session_token or "")
        if session is None:
            return SendResult(
                status=SendStatus.NOT_LOGGED_IN,
                response=SEND_NOT_LOGGED_IN_RESPONSE,
            )

        if self._rate_limiter is not None:
            limited = await self._rate_limiter.check(
                "send",
                session.username,
                policy=DEFAULT_SEND_POLICY,
            )
            if not limited.allowed:
                return SendResult(
                    status=SendStatus.RATE_LIMITED,
                    response=SEND_RATE_LIMITED_RESPONSE,
                )
        try:
            request = build_transfer_request(
                sender=session.username,
                recipient=command.recipient,
                amount=command.amount,
                memo=command.memo,
            )
        except InvalidTransferAmountError:
            return SendResult(
                status=SendStatus.INVALID_AMOUNT,
                response=SEND_INVALID_AMOUNT_RESPONSE,
            )
        except InvalidUsernameError:
            return SendResult(
                status=SendStatus.INVALID_RECIPIENT,
                response=SEND_INVALID_RECIPIENT_RESPONSE,
            )
        except InvalidTransferMemoError:
            return SendResult(
                status=SendStatus.INVALID_MEMO,
                response=SEND_INVALID_MEMO_RESPONSE,
            )
        except SelfTransferError:
            return SendResult(
                status=SendStatus.SELF_TRANSFER,
                response=SEND_SELF_TRANSFER_RESPONSE,
            )

        outcome = await self._transactions.transfer(
            sender=request.sender,
            recipient=request.recipient,
            amount=request.amount,
            memo=request.memo,
            ip_addr=_parse_ip_address(ip_addr),
        )
        if outcome.status is TransferOutcomeStatus.SELF_TRANSFER:
            return SendResult(
                status=SendStatus.SELF_TRANSFER,
                response=SEND_SELF_TRANSFER_RESPONSE,
            )
        if outcome.status is TransferOutcomeStatus.SENDER_NOT_FOUND:
            return SendResult(
                status=SendStatus.SENDER_NOT_FOUND,
                response=SEND_SENDER_NOT_FOUND_RESPONSE,
            )
        if outcome.status is TransferOutcomeStatus.RECIPIENT_NOT_FOUND:
            return SendResult(
                status=SendStatus.RECIPIENT_NOT_FOUND,
                response=SEND_RECIPIENT_NOT_FOUND_RESPONSE,
            )
        if outcome.status is TransferOutcomeStatus.INSUFFICIENT_FUNDS:
            return SendResult(
                status=SendStatus.INSUFFICIENT_FUNDS,
                response=SEND_INSUFFICIENT_FUNDS_RESPONSE,
            )
        if outcome.status is TransferOutcomeStatus.BANNED:
            return SendResult(
                status=SendStatus.BANNED,
                response=SEND_BANNED_RESPONSE,
            )

        tx_hash = outcome.tx_hash
        if tx_hash is None:
            raise RuntimeError("completed transfer is missing its transaction hash")

        await self._invalidate_balance(request.sender)
        await self._invalidate_balance(request.recipient)
        return SendResult(
            status=SendStatus.OK,
            response=f"{SEND_SUCCESS_PREFIX},{tx_hash}",
            tx_hash=tx_hash,
        )

    async def _invalidate_balance(self, username: str) -> None:
        try:
            await self._balances.invalidate(username)
        except Exception:
            logger.warning("failed to invalidate balance cache for %s", username, exc_info=True)


def _parse_ip_address(value: str | None) -> IPv4Address | IPv6Address | None:
    if not value or value == "unknown":
        return None
    try:
        return ip_address(value)
    except ValueError:
        return None
