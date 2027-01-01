"""Strict line-based protocol parser with size and field limits."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Final, NoReturn

from pydantic import BaseModel, ConfigDict, Field

MAX_LINE_BYTES: Final = 2048
MAX_FIELDS: Final = 8
MAX_USERNAME_LENGTH: Final = 64
MAX_PASSWORD_LENGTH: Final = 256
MAX_MEMO_LENGTH: Final = 256
MAX_EMAIL_LENGTH: Final = 254
MAX_TRANSACTIONS: Final = 15

_USERNAME_RE: Final = re.compile(rf"^[A-Za-z0-9_-]{{1,{MAX_USERNAME_LENGTH}}}$")
_EMAIL_RE: Final = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DIFFICULTY_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_INTEGER_RE: Final = re.compile(r"^[0-9]+$")
_IDENTIFIER_PATTERN: Final = r"^[A-Za-z0-9_.-]{1,64}$"
_HOST_PATTERN: Final = r"^(?:https?://)?[A-Za-z0-9._:-]{1,255}$"
MAX_BLOCK_INCREASE_PER_SYNC: Final = 1_000_000

_COMMANDS: Final = frozenset(
    {
        "VER",
        "PING",
        "MOTD",
        "LOGI",
        "BALA",
        "UEXI",
        "GTXL",
        "DISC",
        "JOB",
        "SEND",
        "REGI",
        "CHGP",
        "PoolSync",
        "PoolLogin",
        "PoolLogout",
        "PoolLoginAdd",
        "PoolLoginRemove",
        "WRAP",
        "UNWRAP",
        "Queue",
        "TxQueue",
    }
)


class ProtocolErrorCode(StrEnum):
    """Machine-readable protocol parsing error codes."""

    EMPTY_LINE = "empty_line"
    INVALID_ENCODING = "invalid_encoding"
    LINE_TOO_LONG = "line_too_long"
    CONTROL_CHARACTER = "control_character"
    TOO_MANY_FIELDS = "too_many_fields"
    EMPTY_FIELD = "empty_field"
    UNKNOWN_COMMAND = "unknown_command"
    INVALID_ARGUMENTS = "invalid_arguments"
    INVALID_PAYLOAD = "invalid_payload"


class ProtocolError(ValueError):
    """Typed protocol parsing error safe to map to a generic client failure."""

    def __init__(self, code: ProtocolErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _PoolModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )


class PoolLoginPayload(_PoolModel):
    """Pool login metadata sent by a pool."""

    host: Annotated[str, Field(pattern=_HOST_PATTERN)]
    port: Annotated[int, Field(ge=1, le=65535)]
    identifier: Annotated[str, Field(pattern=_IDENTIFIER_PATTERN)]
    name: Annotated[str, Field(min_length=1, max_length=128)]
    version: Annotated[float, Field(gt=0, le=1_000_000, allow_inf_nan=False)]
    secret: Annotated[str | None, Field(pattern=r"^[A-Za-z0-9_.~-]{32,256}$")] = None
    signature: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{64}$")] = None


class PoolLoginAddPayload(_PoolModel):
    """Pool registration metadata for a new pool."""

    host: Annotated[str, Field(pattern=_HOST_PATTERN)]
    port: Annotated[int, Field(ge=1, le=65535)]
    identifier: Annotated[str, Field(pattern=_IDENTIFIER_PATTERN)]
    name: Annotated[str, Field(min_length=1, max_length=128)]
    hidden: bool = False
    secret: Annotated[str | None, Field(pattern=r"^[A-Za-z0-9_.~-]{32,256}$")] = None
    signature: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{64}$")] = None


class PoolSyncBlocks(_PoolModel):
    """Block increase reported in a pool sync payload."""

    block_increase: Annotated[
        int,
        Field(alias="blockIncrease", ge=0, le=MAX_BLOCK_INCREASE_PER_SYNC),
    ]


class PoolSyncPayload(_PoolModel):
    """Pool health and status payload sent during sync."""

    blocks: PoolSyncBlocks
    cpu: Annotated[float, Field(ge=0, le=1_000_000, allow_inf_nan=False)]
    ram: Annotated[float, Field(ge=0, le=1_000_000, allow_inf_nan=False)]
    connections: Annotated[int, Field(ge=0, le=2_147_483_647)]
    post: bool = False
    secret: Annotated[str | None, Field(pattern=r"^[A-Za-z0-9_.~-]{32,256}$")] = None
    signature: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{64}$")] = None


@dataclass(frozen=True, slots=True)
class VerCommand:
    """Request the server version."""


@dataclass(frozen=True, slots=True)
class PingCommand:
    """Request a Pong response."""


@dataclass(frozen=True, slots=True)
class MotdCommand:
    """Request the message of the day."""


@dataclass(frozen=True, slots=True)
class LoginCommand:
    """Authenticate a user account."""

    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class BalanceCommand:
    """Request the balance of the logged-in user, optionally named explicitly."""

    username: str | None = None


@dataclass(frozen=True, slots=True)
class UserExistsCommand:
    """Check whether a username is registered."""

    username: str


@dataclass(frozen=True, slots=True)
class TransactionsCommand:
    """Request recent transactions for a user."""

    username: str
    limit: int


@dataclass(frozen=True, slots=True)
class DisconnectCommand:
    """Admin request to disconnect a user."""

    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class JobCommand:
    """Legacy DUCO-S1 mining job request."""

    username: str
    difficulty: str = "NET"


@dataclass(frozen=True, slots=True)
class SendCommand:
    """Transfer request from the logged-in account."""

    memo: str
    recipient: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class RegisterCommand:
    """Account registration request."""

    username: str
    password: str = field(repr=False)
    email: str


@dataclass(frozen=True, slots=True)
class ChangePasswordCommand:
    """Password change request for the logged-in account."""

    old_password: str = field(repr=False)
    new_password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PoolSyncCommand:
    """Validated pool sync status payload."""

    payload: PoolSyncPayload


@dataclass(frozen=True, slots=True)
class PoolLoginCommand:
    """Validated pool login metadata."""

    payload: PoolLoginPayload


@dataclass(frozen=True, slots=True)
class LegacyWebCommand:
    """Legacy web-wrapper or disallowed queue command."""

    name: str


@dataclass(frozen=True, slots=True)
class PoolLogoutCommand:
    """Pool logout request identifying the pool to mark offline."""

    identifier: str


@dataclass(frozen=True, slots=True)
class PoolLoginAddCommand:
    """Validated pool registration request with pool password."""

    password: str = field(repr=False)
    payload: PoolLoginAddPayload


@dataclass(frozen=True, slots=True)
class PoolLoginRemoveCommand:
    """Pool removal request with pool password."""

    password: str = field(repr=False)
    identifier: str


Command = (
    VerCommand
    | PingCommand
    | MotdCommand
    | LoginCommand
    | BalanceCommand
    | UserExistsCommand
    | TransactionsCommand
    | DisconnectCommand
    | JobCommand
    | SendCommand
    | RegisterCommand
    | ChangePasswordCommand
    | PoolSyncCommand
    | PoolLoginCommand
    | PoolLogoutCommand
    | PoolLoginAddCommand
    | PoolLoginRemoveCommand
    | LegacyWebCommand
)


def parse_line(raw_line: bytes | str) -> Command:
    """Parse and validate one protocol command line."""
    text = _decode_line(raw_line)
    if not text:
        raise ProtocolError(ProtocolErrorCode.EMPTY_LINE, "empty command")
    _reject_control_characters(text)

    command_name, separator, argument_text = text.partition(",")
    if not command_name:
        raise ProtocolError(ProtocolErrorCode.EMPTY_FIELD, "command name is missing")
    if command_name not in _COMMANDS:
        raise ProtocolError(ProtocolErrorCode.UNKNOWN_COMMAND, "unknown command")

    if command_name.startswith("Pool"):
        return _parse_pool_command(command_name, argument_text if separator else "")
    if command_name in {"WRAP", "UNWRAP", "Queue", "TxQueue"}:
        return LegacyWebCommand(name=command_name)

    fields = text.split(",")
    if len(fields) > MAX_FIELDS:
        raise ProtocolError(ProtocolErrorCode.TOO_MANY_FIELDS, "too many fields")
    if any(not value for value in fields):
        raise ProtocolError(ProtocolErrorCode.EMPTY_FIELD, "empty field")

    args = fields[1:]
    match command_name:
        case "VER":
            _expect_argument_count(command_name, args, 0)
            return VerCommand()
        case "PING":
            _expect_argument_count(command_name, args, 0)
            return PingCommand()
        case "MOTD":
            _expect_argument_count(command_name, args, 0)
            return MotdCommand()
        case "LOGI":
            _expect_argument_count(command_name, args, 2)
            return LoginCommand(
                username=_parse_username(args[0]),
                password=_parse_password(args[1]),
            )
        case "BALA":
            if len(args) > 1:
                raise ProtocolError(
                    ProtocolErrorCode.INVALID_ARGUMENTS,
                    "BALA expects zero or one argument",
                )
            username = _parse_username(args[0]) if args else None
            return BalanceCommand(username=username)
        case "UEXI":
            _expect_argument_count(command_name, args, 1)
            return UserExistsCommand(username=_parse_username(args[0]))
        case "GTXL":
            _expect_argument_count(command_name, args, 2)
            return TransactionsCommand(
                username=_parse_username(args[0]),
                limit=_parse_transaction_limit(args[1]),
            )
        case "DISC":
            _expect_argument_count(command_name, args, 2)
            return DisconnectCommand(
                username=_parse_username(args[0]),
                password=_parse_password(args[1]),
            )
        case "JOB":
            if len(args) not in (1, 2):
                raise ProtocolError(
                    ProtocolErrorCode.INVALID_ARGUMENTS,
                    "JOB expects one or two arguments",
                )
            difficulty = _parse_difficulty(args[1]) if len(args) == 2 else "NET"
            return JobCommand(username=_parse_username(args[0]), difficulty=difficulty)
        case "SEND":
            _expect_argument_count(command_name, args, 3)
            return SendCommand(
                memo=_parse_memo(args[0]),
                recipient=_parse_username(args[1]),
                amount=_parse_amount(args[2]),
            )
        case "REGI":
            _expect_argument_count(command_name, args, 3)
            return RegisterCommand(
                username=_parse_username(args[0]),
                password=_parse_password(args[1]),
                email=_parse_email(args[2]),
            )
        case "CHGP":
            _expect_argument_count(command_name, args, 2)
            return ChangePasswordCommand(
                old_password=_parse_password(args[0]),
                new_password=_parse_password(args[1]),
            )
        case _:
            raise ProtocolError(ProtocolErrorCode.UNKNOWN_COMMAND, "unknown command")


def _decode_line(raw_line: bytes | str) -> str:
    if isinstance(raw_line, bytes):
        raw = raw_line
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith(b"\n"):
            raw = raw[:-1]
        if len(raw) > MAX_LINE_BYTES:
            raise ProtocolError(ProtocolErrorCode.LINE_TOO_LONG, "line exceeds 2048 bytes")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(
                ProtocolErrorCode.INVALID_ENCODING,
                "line is not valid UTF-8",
            ) from exc

    text = raw_line
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProtocolError(
            ProtocolErrorCode.INVALID_ENCODING,
            "line is not valid UTF-8",
        ) from exc
    if len(encoded) > MAX_LINE_BYTES:
        raise ProtocolError(ProtocolErrorCode.LINE_TOO_LONG, "line exceeds 2048 bytes")
    return text


def _reject_control_characters(text: str) -> None:
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ProtocolError(
            ProtocolErrorCode.CONTROL_CHARACTER,
            "control characters are not allowed",
        )


def _expect_argument_count(command_name: str, args: list[str], expected: int) -> None:
    if len(args) != expected:
        raise ProtocolError(
            ProtocolErrorCode.INVALID_ARGUMENTS,
            f"{command_name} expects {expected} argument(s)",
        )


def _parse_username(value: str) -> str:
    if not _USERNAME_RE.fullmatch(value):
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid username")
    return value


def _parse_password(value: str) -> str:
    if not value or len(value) > MAX_PASSWORD_LENGTH:
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid password")
    return value


def _parse_email(value: str) -> str:
    if len(value) > MAX_EMAIL_LENGTH or not _EMAIL_RE.fullmatch(value):
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid email")
    return value


def _parse_memo(value: str) -> str:
    if len(value) > MAX_MEMO_LENGTH:
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid memo")
    return value


def _parse_amount(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid amount") from exc
    if not amount.is_finite() or amount <= 0:
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid amount")
    return amount


def _parse_transaction_limit(value: str) -> int:
    if not _INTEGER_RE.fullmatch(value):
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid transaction limit")
    limit = int(value)
    if limit <= 0:
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid transaction limit")
    return min(limit, MAX_TRANSACTIONS)


def _parse_difficulty(value: str) -> str:
    if not _DIFFICULTY_RE.fullmatch(value):
        raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid difficulty")
    return value


def _parse_pool_command(command_name: str, argument_text: str) -> Command:
    match command_name:
        case "PoolSync":
            sync_payload = _parse_json_payload(argument_text, PoolSyncPayload)
            return PoolSyncCommand(payload=sync_payload)
        case "PoolLogin":
            login_payload = _parse_json_payload(argument_text, PoolLoginPayload)
            return PoolLoginCommand(payload=login_payload)
        case "PoolLogout":
            if "," in argument_text or not re.fullmatch(_IDENTIFIER_PATTERN, argument_text):
                raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid pool identifier")
            return PoolLogoutCommand(identifier=argument_text)
        case "PoolLoginAdd":
            password, separator, payload_text = argument_text.partition(",")
            if not separator:
                raise ProtocolError(
                    ProtocolErrorCode.INVALID_ARGUMENTS,
                    "PoolLoginAdd expects a password and JSON payload",
                )
            return PoolLoginAddCommand(
                password=_parse_password(password),
                payload=_parse_json_payload(payload_text, PoolLoginAddPayload),
            )
        case "PoolLoginRemove":
            password, separator, identifier = argument_text.partition(",")
            if not separator or "," in identifier:
                raise ProtocolError(
                    ProtocolErrorCode.INVALID_ARGUMENTS,
                    "PoolLoginRemove expects a password and identifier",
                )
            _parse_password(password)
            if not re.fullmatch(_IDENTIFIER_PATTERN, identifier):
                raise ProtocolError(ProtocolErrorCode.INVALID_ARGUMENTS, "invalid pool identifier")
            return PoolLoginRemoveCommand(password=password, identifier=identifier)
        case _:
            raise ProtocolError(ProtocolErrorCode.UNKNOWN_COMMAND, "unknown command")


def _parse_json_payload[ModelT: BaseModel](
    payload_text: str,
    model: type[ModelT],
) -> ModelT:
    if not payload_text:
        raise ProtocolError(ProtocolErrorCode.INVALID_PAYLOAD, "missing JSON payload")
    try:
        decoded = json.loads(payload_text, parse_constant=_reject_json_constant)
        return model.model_validate(decoded)
    except ValueError as exc:
        raise ProtocolError(ProtocolErrorCode.INVALID_PAYLOAD, "invalid JSON payload") from exc


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant: {value}")
