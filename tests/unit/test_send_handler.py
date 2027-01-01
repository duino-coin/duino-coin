"""Tests for the SEND transfer handler."""

from dataclasses import dataclass, field
from decimal import Decimal
from ipaddress import IPv4Address, IPv6Address
from typing import Any

import pytest

from duco_server.gateway.handlers.transfers import (
    SEND_INSUFFICIENT_FUNDS_RESPONSE,
    SEND_INVALID_AMOUNT_RESPONSE,
    SEND_INVALID_MEMO_RESPONSE,
    SEND_INVALID_RECIPIENT_RESPONSE,
    SEND_NOT_LOGGED_IN_RESPONSE,
    SEND_RECIPIENT_NOT_FOUND_RESPONSE,
    SEND_SELF_TRANSFER_RESPONSE,
    SEND_SENDER_NOT_FOUND_RESPONSE,
    SendHandler,
    SendResult,
    SendStatus,
)
from duco_server.gateway.protocol import SendCommand
from duco_server.gateway.sessions import Session
from duco_server.infra.repos.transactions import (
    TransferOutcome,
    TransferOutcomeStatus,
)


@dataclass
class FakeSessions:
    """Session store fake mapping tokens to usernames."""

    tokens: dict[str, str] = field(default_factory=lambda: {"token-alice": "alice"})
    calls: list[str] = field(default_factory=list)

    async def get(self, token: str) -> Session | None:
        self.calls.append(token)
        username = self.tokens.get(token)
        return Session(username=username) if username is not None else None


@dataclass
class FakeTransactions:
    """Transaction repository fake recording transfer calls."""

    outcome: TransferOutcome = field(
        default_factory=lambda: TransferOutcome(
            status=TransferOutcomeStatus.COMPLETED,
            tx_hash="ab" * 20,
        )
    )
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def transfer(
        self,
        *,
        sender: str,
        recipient: str,
        amount: Decimal,
        memo: str,
        ip_addr: IPv4Address | IPv6Address | None = None,
    ) -> TransferOutcome:
        self.calls.append(
            {
                "sender": sender,
                "recipient": recipient,
                "amount": amount,
                "memo": memo,
                "ip_addr": ip_addr,
            }
        )
        return self.outcome


@dataclass
class FakeBalances:
    """Balance cache fake recording invalidations and injecting failures."""

    fail_for: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)

    async def invalidate(self, username: str) -> None:
        self.calls.append(username)
        if username in self.fail_for:
            raise RuntimeError("redis unavailable")


def _handler(
    *,
    sessions: FakeSessions | None = None,
    transactions: FakeTransactions | None = None,
    balances: FakeBalances | None = None,
) -> tuple[SendHandler, FakeSessions, FakeTransactions, FakeBalances]:
    session_store = sessions or FakeSessions()
    transaction_repo = transactions or FakeTransactions()
    balance_cache = balances or FakeBalances()
    handler = SendHandler(
        sessions=session_store,  # type: ignore[arg-type]
        transactions=transaction_repo,  # type: ignore[arg-type]
        balances=balance_cache,  # type: ignore[arg-type]
    )
    return handler, session_store, transaction_repo, balance_cache


async def test_send_requires_valid_session() -> None:
    handler, sessions, transactions, balances = _handler()
    command = SendCommand(memo="thanks", recipient="bob", amount=Decimal("1"))

    missing = await handler.handle_send(command, session_token=None)
    assert missing == SendResult(
        status=SendStatus.NOT_LOGGED_IN,
        response=SEND_NOT_LOGGED_IN_RESPONSE,
    )
    assert bool(missing) is False

    invalid = await handler.handle_send(command, session_token="unknown")
    assert invalid.status is SendStatus.NOT_LOGGED_IN
    assert sessions.calls == ["", "unknown"]
    assert transactions.calls == []
    assert balances.calls == []


@pytest.mark.parametrize(
    ("command", "expected_status", "expected_response"),
    [
        (
            SendCommand(memo="x", recipient="bob", amount=Decimal("0")),
            SendStatus.INVALID_AMOUNT,
            SEND_INVALID_AMOUNT_RESPONSE,
        ),
        (
            SendCommand(memo="x", recipient="bob", amount=Decimal("0.00000000001")),
            SendStatus.INVALID_AMOUNT,
            SEND_INVALID_AMOUNT_RESPONSE,
        ),
        (
            SendCommand(memo="x", recipient="bad name", amount=Decimal("1")),
            SendStatus.INVALID_RECIPIENT,
            SEND_INVALID_RECIPIENT_RESPONSE,
        ),
        (
            SendCommand(memo="bad\nmemo", recipient="bob", amount=Decimal("1")),
            SendStatus.INVALID_MEMO,
            SEND_INVALID_MEMO_RESPONSE,
        ),
        (
            SendCommand(memo="x", recipient="alice", amount=Decimal("1")),
            SendStatus.SELF_TRANSFER,
            SEND_SELF_TRANSFER_RESPONSE,
        ),
    ],
)
async def test_send_validates_request_before_hitting_repository(
    command: SendCommand,
    expected_status: SendStatus,
    expected_response: str,
) -> None:
    handler, _, transactions, balances = _handler()

    result = await handler.handle_send(command, session_token="token-alice")

    assert result == SendResult(status=expected_status, response=expected_response)
    assert transactions.calls == []
    assert balances.calls == []


@pytest.mark.parametrize(
    ("outcome_status", "expected_status", "expected_response"),
    [
        (
            TransferOutcomeStatus.SELF_TRANSFER,
            SendStatus.SELF_TRANSFER,
            SEND_SELF_TRANSFER_RESPONSE,
        ),
        (
            TransferOutcomeStatus.SENDER_NOT_FOUND,
            SendStatus.SENDER_NOT_FOUND,
            SEND_SENDER_NOT_FOUND_RESPONSE,
        ),
        (
            TransferOutcomeStatus.RECIPIENT_NOT_FOUND,
            SendStatus.RECIPIENT_NOT_FOUND,
            SEND_RECIPIENT_NOT_FOUND_RESPONSE,
        ),
        (
            TransferOutcomeStatus.INSUFFICIENT_FUNDS,
            SendStatus.INSUFFICIENT_FUNDS,
            SEND_INSUFFICIENT_FUNDS_RESPONSE,
        ),
        (
            TransferOutcomeStatus.BANNED,
            SendStatus.BANNED,
            "NO,This account is banned",
        ),
    ],
)
async def test_send_maps_repository_failures_without_invalidating_cache(
    outcome_status: TransferOutcomeStatus,
    expected_status: SendStatus,
    expected_response: str,
) -> None:
    transactions = FakeTransactions(outcome=TransferOutcome(status=outcome_status))
    handler, _, _, balances = _handler(transactions=transactions)
    command = SendCommand(memo="thanks", recipient="bob", amount=Decimal("1"))

    result = await handler.handle_send(command, session_token="token-alice")

    assert result == SendResult(status=expected_status, response=expected_response)
    assert balances.calls == []


async def test_send_completes_transfer_invalidates_both_balances_and_parses_ip() -> None:
    handler, _, transactions, balances = _handler()
    command = SendCommand(
        memo="-",
        recipient="bob",
        amount=Decimal("12.50000000000"),
    )

    result = await handler.handle_send(
        command,
        session_token="token-alice",
        ip_addr="2001:db8::1",
    )

    assert result == SendResult(
        status=SendStatus.OK,
        response=f"OK,Successfully transferred funds,{'ab' * 20}",
        tx_hash="ab" * 20,
    )
    assert bool(result) is True
    assert transactions.calls == [
        {
            "sender": "alice",
            "recipient": "bob",
            "amount": Decimal("12.50000000000"),
            "memo": "None",
            "ip_addr": IPv6Address("2001:db8::1"),
        }
    ]
    assert balances.calls == ["alice", "bob"]


@pytest.mark.parametrize(
    ("raw_ip", "expected_ip"),
    [
        ("127.0.0.1", IPv4Address("127.0.0.1")),
        ("unknown", None),
        ("not-an-ip", None),
        (None, None),
    ],
)
async def test_send_maps_peer_ip_to_inet_or_none(
    raw_ip: str | None,
    expected_ip: IPv4Address | None,
) -> None:
    handler, _, transactions, _ = _handler()
    command = SendCommand(memo="thanks", recipient="bob", amount=Decimal("1"))

    result = await handler.handle_send(
        command,
        session_token="token-alice",
        ip_addr=raw_ip,
    )

    assert result.status is SendStatus.OK
    assert transactions.calls[0]["ip_addr"] == expected_ip


async def test_send_cache_invalidation_failure_does_not_fail_committed_transfer() -> None:
    balances = FakeBalances(fail_for={"alice"})
    handler, _, _, _ = _handler(balances=balances)
    command = SendCommand(memo="thanks", recipient="bob", amount=Decimal("1"))

    result = await handler.handle_send(command, session_token="token-alice")

    assert result.status is SendStatus.OK
    assert result.tx_hash == "ab" * 20
    assert balances.calls == ["alice", "bob"]


async def test_send_raises_if_completed_outcome_lacks_tx_hash() -> None:
    transactions = FakeTransactions(outcome=TransferOutcome(status=TransferOutcomeStatus.COMPLETED))
    handler, _, _, balances = _handler(transactions=transactions)
    command = SendCommand(memo="thanks", recipient="bob", amount=Decimal("1"))

    with pytest.raises(RuntimeError, match="transaction hash"):
        await handler.handle_send(command, session_token="token-alice")
    assert balances.calls == []
