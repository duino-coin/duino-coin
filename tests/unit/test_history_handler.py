"""Tests for UEXI and GTXL history handlers."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from duco_server.gateway.handlers.history import (
    USER_EXISTS_RESPONSE,
    USER_MISSING_RESPONSE,
    HistoryHandler,
)
from duco_server.gateway.protocol import TransactionsCommand, UserExistsCommand
from duco_server.infra.repos.transactions import TransactionRecord


@dataclass
class FakeUsers:
    """User repository fake with configured existence."""

    exists: bool = True
    calls: list[str] = field(default_factory=list)

    async def user_exists(self, username: str) -> bool:
        self.calls.append(username)
        return self.exists


@dataclass
class FakeTransactions:
    """Transaction repository fake returning queued records."""

    records: tuple[TransactionRecord, ...] = ()
    calls: list[tuple[str, int]] = field(default_factory=list)

    async def get_recent_for_user(
        self,
        username: str,
        limit: int,
    ) -> tuple[TransactionRecord, ...]:
        self.calls.append((username, limit))
        return self.records


def _handler(
    *,
    users: FakeUsers | None = None,
    transactions: FakeTransactions | None = None,
) -> tuple[HistoryHandler, FakeUsers, FakeTransactions]:
    user_repo = users or FakeUsers()
    transaction_repo = transactions or FakeTransactions()
    handler = HistoryHandler(
        users=user_repo,  # type: ignore[arg-type]
        transactions=transaction_repo,  # type: ignore[arg-type]
    )
    return handler, user_repo, transaction_repo


async def test_user_exists_maps_registered_and_missing_users() -> None:
    users = FakeUsers(exists=True)
    handler, _, _ = _handler(users=users)

    assert (
        await handler.handle_user_exists(UserExistsCommand(username="alice"))
        == USER_EXISTS_RESPONSE
    )
    assert users.calls == ["alice"]

    users.exists = False
    assert (
        await handler.handle_user_exists(UserExistsCommand(username="missing"))
        == USER_MISSING_RESPONSE
    )
    assert users.calls == ["alice", "missing"]


async def test_history_queries_are_rate_limited_per_ip() -> None:
    from duco_server.gateway.handlers.history import HISTORY_RATE_LIMITED_RESPONSE
    from duco_server.gateway.ratelimit import RateLimitResult

    class DeniedLimiter:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def check(
            self,
            scope: str,
            identifier: str,
            *,
            policy: object,
            cost: int = 1,
        ) -> RateLimitResult:
            del policy, cost
            self.calls.append((scope, identifier))
            return RateLimitResult(False, 0, 5)

    limiter = DeniedLimiter()
    users = FakeUsers(exists=True)
    transactions = FakeTransactions()
    handler = HistoryHandler(
        users=users,  # type: ignore[arg-type]
        transactions=transactions,  # type: ignore[arg-type]
        rate_limiter=limiter,  # type: ignore[arg-type]
    )

    uexi = await handler.handle_user_exists(
        UserExistsCommand(username="alice"),
        ip_addr="2001:db8::1",
    )
    gtxl = await handler.handle_transactions(
        TransactionsCommand(username="alice", limit=1),
        ip_addr="2001:db8::2",
    )

    assert uexi == HISTORY_RATE_LIMITED_RESPONSE
    assert gtxl == HISTORY_RATE_LIMITED_RESPONSE
    assert users.calls == []
    assert transactions.calls == []
    assert limiter.calls[0][1] == limiter.calls[1][1]


async def test_transactions_empty_history_returns_empty_legacy_dict() -> None:
    handler, _, transactions = _handler()

    response = await handler.handle_transactions(TransactionsCommand(username="alice", limit=15))

    assert response == "{}"
    assert transactions.calls == [("alice", 15)]


async def test_transactions_format_legacy_dict_newest_first() -> None:
    plus_two = timezone(timedelta(hours=2))
    transactions = FakeTransactions(
        records=(
            TransactionRecord(
                ts=datetime(2026, 12, 28, 1, 30, 0, tzinfo=plus_two),
                username="alice",
                delta=Decimal("-12.5000000000"),
                recipient="bob",
                memo="bad\nmemo@x",
                tx_hash="h1",
            ),
            TransactionRecord(
                ts=datetime(2026, 1, 2, 3, 4, 5),
                username="Duino-Coin Masternode",
                delta=Decimal("5.0000000000"),
                recipient=None,
                memo=None,
                tx_hash=None,
            ),
        )
    )
    handler, _, _ = _handler(transactions=transactions)

    response = await handler.handle_transactions(TransactionsCommand(username="alice", limit=10))

    assert response == (
        "{'0': {'Date': '27/12/2026', 'Time': '23:30:00', 'Sender': 'alice', "
        "'Recipient': 'bob', 'Amount': 12.5, 'Hash': 'h1', 'Memo': 'bad memo x'}, "
        "'1': {'Date': '02/01/2026', 'Time': '03:04:05', "
        "'Sender': 'Duino-Coin Masternode', 'Recipient': '', 'Amount': 5.0, "
        "'Hash': '', 'Memo': ''}}"
    )
    assert "\n" not in response
    assert transactions.calls == [("alice", 10)]
