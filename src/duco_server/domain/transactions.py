"""Transactions domain: rewards, transfers, balances, history and idempotency."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from duco_server.domain.accounts import validate_username

MAX_TRANSFER_INTEGER_DIGITS: Final = 20
MAX_TRANSFER_SCALE: Final = 10
MAX_TRANSFER_MEMO_LENGTH: Final = 256


class InvalidTransferAmountError(ValueError):
    """Transfer amount is not positive or does not fit NUMERIC(30,10)."""


class InvalidTransferMemoError(ValueError):
    """Transfer memo is too long or contains control characters."""


class SelfTransferError(ValueError):
    """Sender and recipient are the same account."""


@dataclass(frozen=True, slots=True)
class TransferRequest:
    """Validated internal transfer request."""

    sender: str
    recipient: str
    amount: Decimal
    memo: str


def validate_transfer_amount(amount: Decimal) -> Decimal:
    """Validate that an amount is positive and representable as NUMERIC(30,10)."""
    if not amount.is_finite() or amount <= 0:
        raise InvalidTransferAmountError("transfer amount must be finite and positive")

    decimal_tuple = amount.as_tuple()
    exponent = decimal_tuple.exponent
    if not isinstance(exponent, int):
        raise InvalidTransferAmountError("transfer amount must be finite")

    digits = decimal_tuple.digits
    while exponent < 0 and digits and digits[-1] == 0:
        digits = digits[:-1]
        exponent += 1

    scale = max(-exponent, 0)
    if scale > MAX_TRANSFER_SCALE:
        raise InvalidTransferAmountError("transfer amount has too many decimal places")

    integer_digits = max(len(digits) + exponent, 0)
    if integer_digits > MAX_TRANSFER_INTEGER_DIGITS:
        raise InvalidTransferAmountError("transfer amount has too many integer digits")
    return amount


def normalize_transfer_memo(memo: str) -> str:
    """Validate a transfer memo and map the legacy empty placeholder to `None`."""
    if len(memo) > MAX_TRANSFER_MEMO_LENGTH:
        raise InvalidTransferMemoError("transfer memo exceeds 256 characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in memo):
        raise InvalidTransferMemoError("transfer memo contains control characters")
    if not memo or memo == "-":
        return "None"
    return memo


def build_transfer_request(
    *,
    sender: str,
    recipient: str,
    amount: Decimal,
    memo: str,
) -> TransferRequest:
    """Validate all transfer fields and reject self-transfers."""
    validated_sender = validate_username(sender)
    validated_recipient = validate_username(recipient)
    if validated_sender == validated_recipient:
        raise SelfTransferError("sender and recipient must differ")
    return TransferRequest(
        sender=validated_sender,
        recipient=validated_recipient,
        amount=validate_transfer_amount(amount),
        memo=normalize_transfer_memo(memo),
    )
