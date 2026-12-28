"""Tests for transfer validation in the transactions domain."""

from decimal import Decimal

import pytest

from duco_server.domain.accounts import InvalidUsernameError
from duco_server.domain.transactions import (
    InvalidTransferAmountError,
    InvalidTransferMemoError,
    SelfTransferError,
    build_transfer_request,
    normalize_transfer_memo,
    validate_transfer_amount,
)


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("0.0000000001"),
        Decimal("12.5"),
        Decimal("12.500000000000"),
        Decimal("1E-10"),
        Decimal("1E+19"),
        Decimal("99999999999999999999.9999999999"),
    ],
)
def test_validate_transfer_amount_accepts_numeric_30_10_values(amount: Decimal) -> None:
    assert validate_transfer_amount(amount) is amount


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("0"),
        Decimal("-0.1"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("0.00000000001"),
        Decimal("1E-11"),
        Decimal("100000000000000000000"),
        Decimal("1E+20"),
    ],
)
def test_validate_transfer_amount_rejects_invalid_values(amount: Decimal) -> None:
    with pytest.raises(InvalidTransferAmountError):
        validate_transfer_amount(amount)


def test_normalize_transfer_memo_handles_legacy_placeholders() -> None:
    assert normalize_transfer_memo("") == "None"
    assert normalize_transfer_memo("-") == "None"
    assert normalize_transfer_memo("thanks bob") == "thanks bob"
    assert normalize_transfer_memo("x" * 256) == "x" * 256


@pytest.mark.parametrize("memo", ["x" * 257, "line\nbreak", "tone\t", "delete\x7f"])
def test_normalize_transfer_memo_rejects_invalid_values(memo: str) -> None:
    with pytest.raises(InvalidTransferMemoError):
        normalize_transfer_memo(memo)


def test_build_transfer_request_validates_and_normalizes_fields() -> None:
    request = build_transfer_request(
        sender="alice",
        recipient="bob",
        amount=Decimal("12.50000000000"),
        memo="-",
    )

    assert request.sender == "alice"
    assert request.recipient == "bob"
    assert request.amount == Decimal("12.50000000000")
    assert request.memo == "None"


def test_build_transfer_request_rejects_self_transfer_and_bad_username() -> None:
    with pytest.raises(SelfTransferError):
        build_transfer_request(
            sender="alice",
            recipient="alice",
            amount=Decimal("1"),
            memo="x",
        )
    with pytest.raises(InvalidUsernameError):
        build_transfer_request(
            sender="alice",
            recipient="bad name",
            amount=Decimal("1"),
            memo="x",
        )
    with pytest.raises(InvalidTransferAmountError):
        build_transfer_request(
            sender="alice",
            recipient="bob",
            amount=Decimal("0"),
            memo="x",
        )
    with pytest.raises(InvalidTransferMemoError):
        build_transfer_request(
            sender="alice",
            recipient="bob",
            amount=Decimal("1"),
            memo="bad\nmemo",
        )
