"""Tests for the strict line-based protocol parser."""

from decimal import Decimal

import pytest

from duco_server.gateway.protocol import (
    MAX_LINE_BYTES,
    BalanceCommand,
    ChangePasswordCommand,
    DisconnectCommand,
    JobCommand,
    LoginCommand,
    MotdCommand,
    PingCommand,
    PoolLoginAddCommand,
    PoolLoginAddPayload,
    PoolLoginCommand,
    PoolLoginPayload,
    PoolLoginRemoveCommand,
    PoolLogoutCommand,
    PoolSyncCommand,
    PoolSyncPayload,
    ProtocolError,
    ProtocolErrorCode,
    RegisterCommand,
    SendCommand,
    TransactionsCommand,
    UserExistsCommand,
    VerCommand,
    parse_line,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("VER", VerCommand()),
        (b"PING\r\n", PingCommand()),
        ("MOTD\n", MotdCommand()),
    ],
)
def test_simple_commands(raw: bytes | str, expected: object) -> None:
    assert parse_line(raw) == expected


def test_parse_pool_logout_and_string_login_version() -> None:
    assert parse_line("PoolLogout,rsnode") == PoolLogoutCommand(identifier="rsnode")
    login = parse_line(
        'PoolLogin,{"host":"1.2.3.4","port":6000,"version":"0.3",'
        '"identifier":"rsnode","name":"rs-node-1"}'
    )
    assert isinstance(login, PoolLoginCommand)
    assert login.payload.version == 0.3

    with pytest.raises(ProtocolError):
        parse_line("PoolLogout,bad id")


def test_login_command_hides_password_from_repr() -> None:
    command = parse_line(b"LOGI,alice,top-secret\n")
    assert command == LoginCommand(username="alice", password="top-secret")
    assert "top-secret" not in repr(command)


def test_balance_with_optional_username() -> None:
    assert parse_line("BALA") == BalanceCommand()
    assert parse_line("BALA,alice") == BalanceCommand(username="alice")


def test_user_exists_and_transactions() -> None:
    assert parse_line("UEXI,alice") == UserExistsCommand(username="alice")
    assert parse_line("GTXL,alice,10") == TransactionsCommand(username="alice", limit=10)
    assert parse_line("GTXL,alice,100") == TransactionsCommand(username="alice", limit=15)


def test_disconnect_and_job_commands() -> None:
    disconnect = parse_line("DISC,alice,admin-secret")
    assert disconnect == DisconnectCommand(username="alice", password="admin-secret")
    assert "admin-secret" not in repr(disconnect)

    assert parse_line("JOB,alice") == JobCommand(username="alice", difficulty="NET")
    assert parse_line("JOB,alice,AVR") == JobCommand(username="alice", difficulty="AVR")


def test_send_command() -> None:
    command = parse_line("SEND,thanks,bob,12.5")
    assert command == SendCommand(memo="thanks", recipient="bob", amount=Decimal("12.5"))


def test_register_and_change_password_commands() -> None:
    register = parse_line("REGI,alice,secret,alice@example.com")
    assert register == RegisterCommand(
        username="alice",
        password="secret",
        email="alice@example.com",
    )
    assert "secret" not in repr(register)

    change = parse_line("CHGP,old-secret,new-secret")
    assert change == ChangePasswordCommand(
        old_password="old-secret",
        new_password="new-secret",
    )
    assert "old-secret" not in repr(change)
    assert "new-secret" not in repr(change)


def test_pool_sync_json_with_commas() -> None:
    command = parse_line(
        'PoolSync,{"blocks":{"blockIncrease":3},"cpu":12.5,"ram":40,"connections":7,"post":false}'
    )
    assert isinstance(command, PoolSyncCommand)
    assert isinstance(command.payload, PoolSyncPayload)
    assert command.payload.blocks.block_increase == 3
    assert command.payload.cpu == 12.5
    assert command.payload.ram == 40.0
    assert command.payload.connections == 7
    assert command.payload.post is False


def test_pool_login_payload() -> None:
    command = parse_line(
        'PoolLogin,{"host":"127.0.0.1","port":2811,'
        '"identifier":"pool-1","name":"Pool One","version":4}'
    )
    assert command == PoolLoginCommand(
        payload=PoolLoginPayload(
            host="127.0.0.1",
            port=2811,
            identifier="pool-1",
            name="Pool One",
            version=4.0,
        )
    )


def test_pool_login_add_hides_password_from_repr() -> None:
    command = parse_line(
        'PoolLoginAdd,pool-secret,{"host":"pool.example","port":2811,'
        '"identifier":"pool-1","name":"Pool One","hidden":true}'
    )
    assert isinstance(command, PoolLoginAddCommand)
    assert command.password == "pool-secret"
    assert command.payload == PoolLoginAddPayload(
        host="pool.example",
        port=2811,
        identifier="pool-1",
        name="Pool One",
        hidden=True,
    )
    assert "pool-secret" not in repr(command)


def test_pool_login_remove() -> None:
    command = parse_line("PoolLoginRemove,pool-secret,pool-1")
    assert command == PoolLoginRemoveCommand(password="pool-secret", identifier="pool-1")
    assert "pool-secret" not in repr(command)


def test_line_size_boundary() -> None:
    base = 'PoolSync,{"blocks":{"blockIncrease":1},"cpu":1,"ram":1,"connections":1,"post":false}'
    line = base + " " * (MAX_LINE_BYTES - len(base))
    assert len(line.encode()) == MAX_LINE_BYTES
    assert isinstance(parse_line(line + "\r\n"), PoolSyncCommand)

    with pytest.raises(ProtocolError) as exc_info:
        parse_line(line + " ")
    assert exc_info.value.code is ProtocolErrorCode.LINE_TOO_LONG

    with pytest.raises(ProtocolError) as exc_info:
        parse_line((line + " ").encode())
    assert exc_info.value.code is ProtocolErrorCode.LINE_TOO_LONG


def test_multibyte_line_size_counts_bytes() -> None:
    line = "MOTD" + "é" * 1022
    assert len(line) == 1026
    assert len(line.encode("utf-8")) == 2048
    with pytest.raises(ProtocolError) as exc_info:
        parse_line(line)
    assert exc_info.value.code is ProtocolErrorCode.UNKNOWN_COMMAND

    too_long = line + "a"
    assert len(too_long.encode("utf-8")) == 2049
    with pytest.raises(ProtocolError) as exc_info:
        parse_line(too_long)
    assert exc_info.value.code is ProtocolErrorCode.LINE_TOO_LONG


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("", ProtocolErrorCode.EMPTY_LINE),
        (b"\n", ProtocolErrorCode.EMPTY_LINE),
        (b"\xff", ProtocolErrorCode.INVALID_ENCODING),
        ("\ud800", ProtocolErrorCode.INVALID_ENCODING),
        ("VER\nPING", ProtocolErrorCode.CONTROL_CHARACTER),
        ("VER\x00", ProtocolErrorCode.CONTROL_CHARACTER),
        ("VER\t", ProtocolErrorCode.CONTROL_CHARACTER),
        (",VER", ProtocolErrorCode.EMPTY_FIELD),
        ("VER,", ProtocolErrorCode.EMPTY_FIELD),
        ("PING,,", ProtocolErrorCode.EMPTY_FIELD),
        ("logi,alice,secret", ProtocolErrorCode.UNKNOWN_COMMAND),
        ("PoolUnknown,pool-1", ProtocolErrorCode.UNKNOWN_COMMAND),
        ("VER,1", ProtocolErrorCode.INVALID_ARGUMENTS),
        ("PING,1", ProtocolErrorCode.INVALID_ARGUMENTS),
        ("MOTD,1", ProtocolErrorCode.INVALID_ARGUMENTS),
        ("VER,1,2,3,4,5,6,7,8", ProtocolErrorCode.TOO_MANY_FIELDS),
    ],
)
def test_line_errors(raw: bytes | str, code: ProtocolErrorCode) -> None:
    with pytest.raises(ProtocolError) as exc_info:
        parse_line(raw)
    assert exc_info.value.code is code
    assert exc_info.value.message


@pytest.mark.parametrize(
    "raw",
    [
        "LOGI",
        "LOGI,alice",
        "LOGI,alice,secret,extra",
        "LOGI,bad user,secret",
        "LOGI,alice," + "p" * 257,
        "BALA,alice,extra",
        "BALA,bad user",
        "UEXI",
        "UEXI,bad!",
        "GTXL,alice",
        "GTXL,alice,0",
        "GTXL,alice,-1",
        "GTXL,alice,1.5",
        "GTXL,alice,abc",
        "DISC",
        "DISC,alice",
        "DISC,bad user,secret",
        "JOB",
        "JOB,alice,AVR,extra",
        "JOB,alice,bad!",
        "SEND,thanks,bob",
        "SEND,thanks,bob,0",
        "SEND,thanks,bob,-1",
        "SEND,thanks,bob,abc",
        "SEND,thanks,bob,NaN",
        "SEND,thanks,bob,Infinity",
        "SEND," + "m" * 257 + ",bob,1",
        "SEND,thanks,bad!,1",
        "REGI,alice,secret",
        "REGI,alice,secret,not-an-email",
        "REGI,alice,secret," + "a" * 245 + "@example.com",
        "REGI,bad user,secret,alice@example.com",
        "CHGP",
        "CHGP,old",
        "CHGP," + "p" * 257 + ",new",
    ],
)
def test_invalid_arguments(raw: str) -> None:
    with pytest.raises(ProtocolError) as exc_info:
        parse_line(raw)
    assert exc_info.value.code is ProtocolErrorCode.INVALID_ARGUMENTS


@pytest.mark.parametrize(
    "raw",
    [
        "PoolSync",
        "PoolSync,not-json",
        "PoolSync,[]",
        'PoolSync,{"blocks":{"blockIncrease":1},"cpu":1,"ram":1,"connections":1,'
        '"post":false,"extra":true}',
        'PoolSync,{"blocks":{"blockIncrease":-1},"cpu":1,"ram":1,"connections":1}',
        'PoolSync,{"blocks":{"blockIncrease":1},"cpu":-1,"ram":1,"connections":1}',
        'PoolSync,{"blocks":{"blockIncrease":1},"cpu":1,"ram":1,"connections":-1}',
        'PoolSync,{"blocks":{"blockIncrease":1},"cpu":NaN,"ram":1,"connections":1}',
        'PoolLogin,{"host":"127.0.0.1","port":0,"identifier":"pool-1","name":"Pool","version":4}',
        'PoolLogin,{"host":"bad host","port":2811,"identifier":"pool-1","name":"Pool","version":4}',
        'PoolLogin,{"host":"127.0.0.1","port":2811,"identifier":"bad id",'
        '"name":"Pool","version":4}',
        'PoolLogin,{"host":"127.0.0.1","port":2811,"identifier":"pool-1",'
        '"name":"Pool","version":0}',
        'PoolLogin,{"host":"127.0.0.1","port":2811,"identifier":"pool-1",'
        '"name":"Pool","version":4,"extra":true}',
        "PoolLoginAdd",
        "PoolLoginAdd,pool-secret",
        "PoolLoginAdd,pool-secret,",
        'PoolLoginAdd,pool-secret,{"host":"pool.example","port":0,'
        '"identifier":"pool-1","name":"Pool"}',
    ],
)
def test_invalid_pool_payloads(raw: str) -> None:
    with pytest.raises(ProtocolError) as exc_info:
        parse_line(raw)
    assert exc_info.value.code in {
        ProtocolErrorCode.INVALID_ARGUMENTS,
        ProtocolErrorCode.INVALID_PAYLOAD,
    }


def test_invalid_pool_login_remove() -> None:
    with pytest.raises(ProtocolError) as exc_info:
        parse_line("PoolLoginRemove,pool-secret")
    assert exc_info.value.code is ProtocolErrorCode.INVALID_ARGUMENTS

    with pytest.raises(ProtocolError) as exc_info:
        parse_line("PoolLoginRemove,pool-secret,pool-1,extra")
    assert exc_info.value.code is ProtocolErrorCode.INVALID_ARGUMENTS

    with pytest.raises(ProtocolError) as exc_info:
        parse_line("PoolLoginRemove,pool-secret,bad id")
    assert exc_info.value.code is ProtocolErrorCode.INVALID_ARGUMENTS


def test_pool_payload_validation_error_is_typed() -> None:
    invalid_payloads = [
        "PoolLogin",
        "PoolLogin,",
        "PoolLogin,{}",
        "PoolSync,{",
    ]
    for raw in invalid_payloads:
        with pytest.raises(ProtocolError) as exc_info:
            parse_line(raw)
        assert exc_info.value.code is ProtocolErrorCode.INVALID_PAYLOAD


def test_pool_sync_rejects_infinite_telemetry() -> None:
    with pytest.raises(ProtocolError):
        parse_line(
            b'PoolSync,{"blocks":{"blockIncrease":1},"cpu":1e400,'
            b'"ram":0,"connections":1,"post":false}'
        )
