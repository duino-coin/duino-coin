"""Tests for the asyncio gateway server connection loop."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest

from duco_server.gateway.handlers.accounts import (
    ChangePasswordResult,
    ChangePasswordStatus,
    RegisterResult,
    RegisterStatus,
)
from duco_server.gateway.handlers.auth import (
    DISCONNECT_INVALID_AUTH_RESPONSE,
    LOGIN_INVALID_RESPONSE,
    LOGIN_OK_RESPONSE,
    DisconnectResult,
    DisconnectStatus,
    LoginResult,
    LoginStatus,
)
from duco_server.gateway.handlers.balance import (
    BalanceResult,
    BalanceStatus,
)
from duco_server.gateway.handlers.misc import MiscHandler
from duco_server.gateway.handlers.pool_sync import PoolLoginResult
from duco_server.gateway.handlers.transfers import SendResult, SendStatus
from duco_server.gateway.protocol import (
    BalanceCommand,
    ChangePasswordCommand,
    DisconnectCommand,
    LoginCommand,
    PoolLoginAddCommand,
    PoolLoginAddPayload,
    PoolLoginCommand,
    PoolLoginPayload,
    PoolLoginRemoveCommand,
    PoolSyncBlocks,
    PoolSyncCommand,
    PoolSyncPayload,
    RegisterCommand,
    SendCommand,
    TransactionsCommand,
    UserExistsCommand,
)
from duco_server.gateway.server import (
    INTERNAL_ERROR_RESPONSE,
    PROTOCOL_ERROR_RESPONSE,
    TOO_MANY_CONNECTIONS_RESPONSE,
    UPDATE_MINER_RESPONSE,
    GatewayServer,
)


@dataclass
class FakeAuth:
    """Auth handler fake returning queued session tokens."""

    tokens: list[str] = field(default_factory=lambda: ["token-1"])
    login_delay: float = 0.0
    fail_login: bool = False
    login_calls: list[tuple[str, str, str]] = field(default_factory=list)
    disconnect_calls: list[tuple[DisconnectCommand, str]] = field(default_factory=list)
    admin_secret: str = "admin-secret"
    revoked: list[str] = field(default_factory=list)
    revoke_error: bool = False

    async def handle_login(
        self,
        command: LoginCommand,
        *,
        ip_addr: str,
    ) -> LoginResult:
        self.login_calls.append((command.username, command.password, ip_addr))
        if self.login_delay > 0:
            await asyncio.sleep(self.login_delay)
        if self.fail_login:
            raise RuntimeError("database down")
        if command.password != "good":
            return LoginResult(
                status=LoginStatus.INVALID_CREDENTIALS,
                response=LOGIN_INVALID_RESPONSE,
            )
        return LoginResult(
            status=LoginStatus.OK,
            response=LOGIN_OK_RESPONSE,
            token=self.tokens.pop(0),
        )

    async def handle_disconnect(
        self,
        command: DisconnectCommand,
        *,
        ip_addr: str,
    ) -> DisconnectResult:
        self.disconnect_calls.append((command, ip_addr))
        if command.password != self.admin_secret:
            return DisconnectResult(
                status=DisconnectStatus.INVALID_AUTH,
                response=DISCONNECT_INVALID_AUTH_RESPONSE,
            )
        return DisconnectResult(
            status=DisconnectStatus.OK,
            response=f"OK,Added {command.username} to disconnect list",
            revoked_sessions=2,
        )

    async def revoke_session(self, token: str) -> bool:
        self.revoked.append(token)
        if self.revoke_error:
            raise RuntimeError("redis down")
        return True


@dataclass
class FakeAccounts:
    """Account handler fake recording REGI and CHGP calls."""

    register_response: str = "OK"
    change_password_response: str = "OK,Your password has been changed"
    register_calls: list[tuple[RegisterCommand, str]] = field(default_factory=list)
    change_password_calls: list[tuple[ChangePasswordCommand, str | None]] = field(
        default_factory=list
    )

    async def handle_register(
        self,
        command: RegisterCommand,
        *,
        ip_addr: str,
    ) -> RegisterResult:
        self.register_calls.append((command, ip_addr))
        return RegisterResult(
            status=RegisterStatus.OK,
            response=self.register_response,
        )

    async def handle_change_password(
        self,
        command: ChangePasswordCommand,
        *,
        session_token: str | None,
    ) -> ChangePasswordResult:
        self.change_password_calls.append((command, session_token))
        return ChangePasswordResult(
            status=ChangePasswordStatus.OK,
            response=self.change_password_response,
        )


@dataclass
class FakeBalance:
    """Balance handler fake recording session tokens."""

    calls: list[tuple[BalanceCommand, str | None]] = field(default_factory=list)

    async def handle_balance(
        self,
        command: BalanceCommand,
        *,
        session_token: str | None,
    ) -> BalanceResult:
        self.calls.append((command, session_token))
        if session_token is None:
            return BalanceResult(
                status=BalanceStatus.NOT_LOGGED_IN,
                response="NO,Not logged in",
            )
        return BalanceResult(
            status=BalanceStatus.OK,
            response="12.5",
            balance=Decimal("12.5"),
        )


@dataclass
class FakeSend:
    """Transfer handler fake recording SEND command context."""

    response: str = f"OK,Successfully transferred funds,{'ab' * 20}"
    calls: list[tuple[SendCommand, str | None, str | None]] = field(default_factory=list)

    async def handle_send(
        self,
        command: SendCommand,
        *,
        session_token: str | None,
        ip_addr: str | None = None,
    ) -> SendResult:
        self.calls.append((command, session_token, ip_addr))
        if session_token is None:
            return SendResult(
                status=SendStatus.NOT_LOGGED_IN,
                response="NO,Not logged in",
            )
        return SendResult(
            status=SendStatus.OK,
            response=self.response,
            tx_hash="ab" * 20,
        )


@dataclass
class FakeHistory:
    """History handler fake recording UEXI and GTXL calls."""

    user_exists_response: str = "OK,User is registered"
    transactions_response: str = "{}"
    user_exists_calls: list[UserExistsCommand] = field(default_factory=list)
    transactions_calls: list[TransactionsCommand] = field(default_factory=list)

    async def handle_user_exists(
        self,
        command: UserExistsCommand,
        *,
        ip_addr: str | None = None,
    ) -> str:
        del ip_addr
        self.user_exists_calls.append(command)
        return self.user_exists_response

    async def handle_transactions(
        self,
        command: TransactionsCommand,
        *,
        ip_addr: str | None = None,
    ) -> str:
        del ip_addr
        self.transactions_calls.append(command)
        return self.transactions_response


@dataclass
class FakePools:
    """Pool handler fake recording login, sync and management calls."""

    login_response: str = "LoginOK"
    sync_response: str = "SyncOK"
    add_response: str = "LoginOK"
    remove_response: str = "DeletedOK"
    login_calls: list[PoolLoginCommand] = field(default_factory=list)
    sync_calls: list[tuple[PoolSyncCommand, str | None]] = field(default_factory=list)
    add_calls: list[PoolLoginAddCommand] = field(default_factory=list)
    remove_calls: list[PoolLoginRemoveCommand] = field(default_factory=list)

    logout_response: str = "LogoutOK"
    logout_calls: list[str] = field(default_factory=list)

    async def handle_logout(
        self,
        command: object,
        *,
        pool_identifier: str | None = None,
        ip_addr: str | None = None,
    ) -> str:
        identifier = getattr(command, "identifier", "")
        del pool_identifier, ip_addr
        self.logout_calls.append(str(identifier))
        return self.logout_response

    async def handle_login(
        self,
        command: PoolLoginCommand,
        *,
        ip_addr: str | None = None,
    ) -> PoolLoginResult:
        del ip_addr
        self.login_calls.append(command)
        identifier = command.payload.identifier if self.login_response == "LoginOK" else None
        return PoolLoginResult(response=self.login_response, identifier=identifier)

    async def handle_sync(
        self,
        command: PoolSyncCommand,
        *,
        pool_identifier: str | None,
        ip_addr: str | None = None,
    ) -> str:
        del ip_addr
        self.sync_calls.append((command, pool_identifier))
        if pool_identifier is None:
            return "No PoolID provided"
        return self.sync_response

    async def handle_add(
        self,
        command: PoolLoginAddCommand,
        *,
        ip_addr: str | None = None,
    ) -> str:
        del ip_addr
        self.add_calls.append(command)
        return self.add_response

    async def handle_remove(
        self,
        command: PoolLoginRemoveCommand,
        *,
        ip_addr: str | None = None,
    ) -> str:
        del ip_addr
        self.remove_calls.append(command)
        return self.remove_response

    async def handle_logout_placeholder(self) -> None:
        return None


@dataclass
class FakeConnectionLimiter:
    """Connection limiter fake recording acquire/release calls."""

    allow: bool = True
    acquired: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)

    async def acquire(self, ip_addr: str) -> bool:
        self.acquired.append(ip_addr)
        return self.allow

    async def release(self, ip_addr: str) -> None:
        self.released.append(ip_addr)


class FakeReader:
    """Stream reader fake yielding preloaded lines or exceptions."""

    def __init__(self, lines: list[bytes | Exception]) -> None:
        self.lines: deque[bytes | Exception] = deque(lines)
        self.read_calls = 0

    async def readline(self) -> bytes:
        self.read_calls += 1
        if not self.lines:
            return b""
        item = self.lines.popleft()
        if isinstance(item, Exception):
            raise item
        return item


class BlockingReader:
    """Stream reader that blocks until canceled or timed out."""

    def __init__(self) -> None:
        self.read_calls = 0

    async def readline(self) -> bytes:
        self.read_calls += 1
        await asyncio.Event().wait()
        return b""


class FakeWriter:
    """Stream writer fake capturing responses and close state."""

    def __init__(
        self,
        *,
        peer: tuple[str, int] | None = ("127.0.0.1", 40000),
        fail_write: bool = False,
    ) -> None:
        self.peer = peer
        self.fail_write = fail_write
        self.chunks: list[bytes] = []
        self.closed = False
        self.wait_closed_calls = 0

    def write(self, data: bytes) -> None:
        if self.fail_write:
            raise ConnectionError("broken pipe")
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.wait_closed_calls += 1

    def is_closing(self) -> bool:
        return self.closed

    def get_extra_info(self, name: str) -> object:
        if name == "peername":
            return self.peer
        return None

    def responses(self) -> list[str]:
        return [chunk.decode("utf-8").removesuffix("\n") for chunk in self.chunks]


class FakeListener:
    """Fake asyncio.Server listener."""

    def __init__(self) -> None:
        self.closed = False
        self.served = False

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    async def serve_forever(self) -> None:
        self.served = True


def _make_server(
    *,
    auth: FakeAuth | None = None,
    accounts: FakeAccounts | None = None,
    balance: FakeBalance | None = None,
    send: FakeSend | None = None,
    history: FakeHistory | None = None,
    pools: FakePools | None = None,
    limiter: FakeConnectionLimiter | None = None,
    idle_timeout: float = 1.0,
    command_timeout: float = 1.0,
    port: int = 2806,
    trusted_proxy_networks: tuple[Any, ...] = (),
) -> tuple[GatewayServer, FakeAuth, FakeBalance, FakeConnectionLimiter]:
    auth_handler = auth or FakeAuth()
    account_handler = accounts or FakeAccounts()
    balance_handler = balance or FakeBalance()
    send_handler = send or FakeSend()
    history_handler = history or FakeHistory()
    pool_handler = pools or FakePools()
    connection_limiter = limiter or FakeConnectionLimiter()
    server = GatewayServer(
        auth=auth_handler,  # type: ignore[arg-type]
        accounts=account_handler,  # type: ignore[arg-type]
        balance=balance_handler,  # type: ignore[arg-type]
        send=send_handler,  # type: ignore[arg-type]
        history=history_handler,  # type: ignore[arg-type]
        pools=pool_handler,  # type: ignore[arg-type]
        misc=MiscHandler(server_ver="2.0.0", motd="Welcome"),
        connection_limiter=connection_limiter,  # type: ignore[arg-type]
        host="127.0.0.1",
        port=port,
        idle_timeout=idle_timeout,
        command_timeout=command_timeout,
        trusted_proxy_networks=trusted_proxy_networks,  # type: ignore[arg-type]
    )
    return server, auth_handler, balance_handler, connection_limiter


def test_gateway_server_validates_arguments() -> None:
    with pytest.raises(ValueError, match="port"):
        _make_server(port=65536)
    with pytest.raises(ValueError, match="port"):
        _make_server(port=-1)
    with pytest.raises(ValueError, match="idle timeout"):
        _make_server(idle_timeout=0)
    with pytest.raises(ValueError, match="command timeout"):
        _make_server(command_timeout=0)


async def test_start_serve_and_close_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    listener = FakeListener()
    captured: dict[str, Any] = {}

    async def fake_start_server(callback: Any, **kwargs: Any) -> FakeListener:
        captured["callback"] = callback
        captured.update(kwargs)
        return listener

    monkeypatch.setattr(asyncio, "start_server", fake_start_server)
    server, _, _, _ = _make_server(port=2810)

    started = await server.start()
    assert started is listener
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 2810
    assert captured["limit"] == 2050
    assert callable(captured["callback"])

    with pytest.raises(RuntimeError, match="already started"):
        await server.start()

    await server.serve_forever()
    assert listener.served is True

    await server.close()
    assert listener.closed is True


async def test_close_without_start_is_noop() -> None:
    server, _, _, _ = _make_server()
    await server.close()


async def test_connection_dispatches_commands_and_binds_session() -> None:
    auth = FakeAuth(tokens=["token-1", "token-2"])
    reader = FakeReader(
        [
            b"VER\n",
            b"PING\n",
            b"MOTD\n",
            b"LOGI,alice,good\n",
            b"BALA\n",
            b"BALA,bob\n",
            b"LOGI,alice,good\n",
            b"BALA\n",
        ]
    )
    writer = FakeWriter()
    server, _, balance, limiter = _make_server(auth=auth)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [
        "2.0.0",
        "Pong!",
        "Welcome",
        "OK",
        "12.5",
        "12.5",
        "OK",
        "12.5",
    ]
    assert auth.login_calls == [
        ("alice", "good", "127.0.0.1"),
        ("alice", "good", "127.0.0.1"),
    ]
    assert [token for _, token in balance.calls] == ["token-1", "token-1", "token-2"]
    assert balance.calls[1][0] == BalanceCommand(username="bob")
    assert auth.revoked == ["token-1", "token-2"]
    assert limiter.acquired == ["127.0.0.1"]
    assert limiter.released == ["127.0.0.1"]
    assert writer.closed is True


async def test_failed_login_does_not_create_or_revoke_session() -> None:
    reader = FakeReader([b"LOGI,alice,bad\n", b"BALA\n"])
    writer = FakeWriter()
    server, auth, balance, _ = _make_server()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [LOGIN_INVALID_RESPONSE, "NO,Not logged in"]
    assert auth.revoked == []
    assert balance.calls == [(BalanceCommand(), None)]


class FakeChunkReader:
    """StreamReader fake exposing read() for unterminated command tests."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = deque(chunks)

    async def read(self, size: int) -> bytes:
        del size
        if not self.chunks:
            return b""
        return self.chunks.popleft()


async def test_unterminated_pool_login_command_is_processed() -> None:
    pools = FakePools()
    server, _, _, _ = _make_server(pools=pools)
    server._greeting = "4.0"
    login = (
        b"PoolLogin," + b'{"host":"1.2.3.4","port":6000,"version":"0.3",'
        b'"identifier":"pool-1","name":"pool"}'
    )
    reader = FakeChunkReader([login])
    writer = FakeWriter()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["4.0", "LoginOK"]
    assert len(pools.login_calls) == 1


class SlowChunkReader:
    """Return one partial chunk, then stall like a slow TCP split."""

    def __init__(self, first: bytes) -> None:
        self.first = first
        self.calls = 0

    async def read(self, size: int) -> bytes:
        del size
        self.calls += 1
        if self.calls == 1:
            return self.first
        await asyncio.sleep(0.08)
        return b""


async def test_partial_non_pool_command_is_not_executed() -> None:
    send = FakeSend()
    server, _, _, _ = _make_server(send=send)
    reader = SlowChunkReader(b"SEND,thanks,bob,100")

    await server.handle_connection(reader, FakeWriter())  # type: ignore[arg-type]

    assert send.calls == []


async def test_trusted_proxy_protocol_header_sets_client_ip() -> None:
    from ipaddress import ip_network

    auth = FakeAuth()
    server, _, _, _ = _make_server(
        auth=auth,
        trusted_proxy_networks=(ip_network("127.0.0.1/32"),),
    )
    reader = FakeReader(
        [
            b"PROXY TCP4 203.0.113.5 10.0.0.1 12345 2806\r\n",
            b"LOGI,alice,good\n",
        ]
    )

    await server.handle_connection(reader, FakeWriter())  # type: ignore[arg-type]

    assert auth.login_calls == [("alice", "good", "203.0.113.5")]


async def test_logout_clears_bound_pool_identifier() -> None:
    pools = FakePools()
    server, _, _, _ = _make_server(pools=pools)
    reader = FakeReader(
        [
            b'PoolLogin,{"host":"127.0.0.1","port":2811,'
            b'"identifier":"pool-1","name":"Pool One","version":4}\n',
            b"PoolLogout,pool-1\n",
            b'PoolSync,{"blocks":{"blockIncrease":2},"cpu":1,"ram":2,'
            b'"connections":3,"post":false}\n',
        ]
    )
    writer = FakeWriter()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["LoginOK", "LogoutOK", "No PoolID provided"]
    assert pools.sync_calls[-1][1] is None


async def test_connection_sends_greeting_when_configured() -> None:
    server, _, _, _ = _make_server()
    server._greeting = "4.0"
    reader = FakeReader([b"PING\n"])
    writer = FakeWriter()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["4.0", "Pong!"]


async def test_pool_logout_command_is_dispatched() -> None:
    pools = FakePools()
    server, _, _, _ = _make_server(pools=pools)
    reader = FakeReader([b"PoolLogout,pool-1\n"])
    writer = FakeWriter()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["LogoutOK"]
    assert writer.chunks == [b"LogoutOK"]
    assert pools.logout_calls == ["pool-1"]


async def test_legacy_command_responses_and_protocol_fallback() -> None:
    reader = FakeReader(
        [
            b"JOB,alice\n",
            b"DISC,alice,pass\n",
            b"Unknown,value\n",
        ]
    )
    writer = FakeWriter()
    server, _, _, _ = _make_server()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [
        UPDATE_MINER_RESPONSE,
        "NO,Incorrect password",
        PROTOCOL_ERROR_RESPONSE,
    ]


async def test_pool_sync_uses_pool_identifier_bound_by_connection_login() -> None:
    pools = FakePools()
    reader = FakeReader(
        [
            b'PoolSync,{"blocks":{"blockIncrease":2},"cpu":1,"ram":2,'
            b'"connections":3,"post":false}\n',
            b'PoolLogin,{"host":"127.0.0.1","port":2811,'
            b'"identifier":"pool-1","name":"Pool One","version":4}\n',
            b'PoolSync,{"blocks":{"blockIncrease":2},"cpu":1,"ram":2,'
            b'"connections":3,"post":false}\n',
        ]
    )
    writer = FakeWriter()
    server, _, _, _ = _make_server(pools=pools)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["No PoolID provided", "LoginOK", "SyncOK"]
    sync_command = PoolSyncCommand(
        payload=PoolSyncPayload(
            blocks=PoolSyncBlocks(blockIncrease=2),
            cpu=1.0,
            ram=2.0,
            connections=3,
            post=False,
        )
    )
    assert pools.sync_calls == [
        (sync_command, None),
        (sync_command, "pool-1"),
    ]


async def test_pool_management_commands_are_dispatched() -> None:
    pools = FakePools()
    reader = FakeReader(
        [
            b'PoolLogin,{"host":"127.0.0.1","port":2811,'
            b'"identifier":"pool-1","name":"Pool One","version":4}\n',
            b'PoolLoginAdd,secret,{"host":"pool.example","port":2811,'
            b'"identifier":"pool-1","name":"Pool One","hidden":true}\n',
            b"PoolLoginRemove,secret,pool-1\n",
        ]
    )
    writer = FakeWriter()
    server, _, _, _ = _make_server(pools=pools)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["LoginOK", "LoginOK", "DeletedOK"]
    assert pools.login_calls == [
        PoolLoginCommand(
            payload=PoolLoginPayload(
                host="127.0.0.1",
                port=2811,
                identifier="pool-1",
                name="Pool One",
                version=4.0,
            )
        )
    ]
    assert pools.add_calls == [
        PoolLoginAddCommand(
            password="secret",
            payload=PoolLoginAddPayload(
                host="pool.example",
                port=2811,
                identifier="pool-1",
                name="Pool One",
                hidden=True,
            ),
        )
    ]
    assert pools.remove_calls == [PoolLoginRemoveCommand(password="secret", identifier="pool-1")]


async def test_disconnect_command_is_dispatched_with_peer_ip() -> None:
    auth = FakeAuth(admin_secret="admin-secret")
    reader = FakeReader([b"DISC,alice,admin-secret\n"])
    writer = FakeWriter()
    server, _, _, _ = _make_server(auth=auth)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["OK,Added alice to disconnect list"]
    assert auth.disconnect_calls == [
        (
            DisconnectCommand(username="alice", password="admin-secret"),
            "127.0.0.1",
        )
    ]


async def test_registration_and_password_change_commands_are_dispatched() -> None:
    accounts = FakeAccounts()
    reader = FakeReader(
        [
            b"REGI,alice,pass,Alice@Example.com\n",
            b"CHGP,old,new\n",
            b"LOGI,alice,good\n",
            b"CHGP,old,new\n",
        ]
    )
    writer = FakeWriter()
    server, _, _, _ = _make_server(accounts=accounts)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [
        "OK",
        "OK,Your password has been changed",
        "OK",
        "OK,Your password has been changed",
    ]
    assert accounts.register_calls == [
        (
            RegisterCommand(
                username="alice",
                password="pass",
                email="Alice@Example.com",
            ),
            "127.0.0.1",
        ),
    ]
    assert accounts.change_password_calls == [
        (
            ChangePasswordCommand(old_password="old", new_password="new"),
            None,
        ),
        (
            ChangePasswordCommand(old_password="old", new_password="new"),
            "token-1",
        ),
    ]


async def test_query_commands_are_dispatched_to_history_handler() -> None:
    history = FakeHistory(
        user_exists_response="NO,User is not registered",
        transactions_response="{}",
    )
    reader = FakeReader([b"UEXI,alice\n", b"GTXL,alice,10\n"])
    writer = FakeWriter()
    server, _, _, _ = _make_server(history=history)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["NO,User is not registered", "{}"]
    assert history.user_exists_calls == [UserExistsCommand(username="alice")]
    assert history.transactions_calls == [
        TransactionsCommand(username="alice", limit=10),
    ]


async def test_send_command_is_dispatched_with_session_and_peer_ip() -> None:
    send = FakeSend(response="OK,Successfully transferred funds,abc")
    reader = FakeReader(
        [
            b"SEND,memo,bob,1\n",
            b"LOGI,alice,good\n",
            b"SEND,thanks,bob,12.5\n",
        ]
    )
    writer = FakeWriter()
    server, _, _, _ = _make_server(send=send)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [
        "NO,Not logged in",
        "OK",
        "OK,Successfully transferred funds,abc",
    ]
    assert send.calls == [
        (SendCommand(memo="memo", recipient="bob", amount=Decimal("1")), None, "127.0.0.1"),
        (
            SendCommand(memo="thanks", recipient="bob", amount=Decimal("12.5")),
            "token-1",
            "127.0.0.1",
        ),
    ]


async def test_invalid_lines_are_rejected_and_long_lines_close_connection() -> None:
    reader = FakeReader(
        [
            b"UNKNOWN\n",
            b"PING\n",
            ValueError("Separator is not found"),
            b"PING\n",
        ]
    )
    writer = FakeWriter()
    server, _, _, limiter = _make_server()

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [PROTOCOL_ERROR_RESPONSE, "Pong!", PROTOCOL_ERROR_RESPONSE]
    assert reader.read_calls == 3
    assert writer.closed is True
    assert limiter.released == ["127.0.0.1"]


async def test_connection_limit_denies_without_reading_or_releasing() -> None:
    reader = FakeReader([b"PING\n"])
    writer = FakeWriter(peer=None)
    limiter = FakeConnectionLimiter(allow=False)
    server, _, _, _ = _make_server(limiter=limiter)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert limiter.acquired == ["unknown"]
    assert limiter.released == []
    assert reader.read_calls == 0
    assert writer.responses() == [TOO_MANY_CONNECTIONS_RESPONSE]
    assert writer.closed is True


async def test_idle_timeout_closes_connection() -> None:
    reader = BlockingReader()
    writer = FakeWriter()
    server, _, _, limiter = _make_server(idle_timeout=0.01)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert reader.read_calls == 1
    assert writer.chunks == []
    assert writer.closed is True
    assert limiter.released == ["127.0.0.1"]


async def test_command_timeout_returns_generic_error() -> None:
    auth = FakeAuth(login_delay=0.05)
    reader = FakeReader([b"LOGI,alice,good\n"])
    writer = FakeWriter()
    server, _, _, limiter = _make_server(auth=auth, command_timeout=0.01)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [INTERNAL_ERROR_RESPONSE]
    assert writer.closed is True
    assert limiter.released == ["127.0.0.1"]


async def test_handler_error_returns_generic_error_and_revokes_session() -> None:
    auth = FakeAuth(fail_login=True)
    reader = FakeReader([b"LOGI,alice,good\n"])
    writer = FakeWriter()
    server, _, _, limiter = _make_server(auth=auth)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == [INTERNAL_ERROR_RESPONSE]
    assert writer.closed is True
    assert limiter.released == ["127.0.0.1"]


async def test_revocation_errors_do_not_break_cleanup() -> None:
    auth = FakeAuth(revoke_error=True)
    reader = FakeReader([b"LOGI,alice,good\n"])
    writer = FakeWriter()
    server, _, _, limiter = _make_server(auth=auth)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert writer.responses() == ["OK"]
    assert auth.revoked == ["token-1"]
    assert writer.closed is True
    assert limiter.released == ["127.0.0.1"]


async def test_write_failure_stops_connection_cleanly() -> None:
    auth = FakeAuth()
    reader = FakeReader([b"LOGI,alice,good\n"])
    writer = FakeWriter(fail_write=True)
    server, _, _, limiter = _make_server(auth=auth)

    await server.handle_connection(reader, writer)  # type: ignore[arg-type]

    assert auth.revoked == ["token-1"]
    assert writer.closed is True
    assert limiter.released == ["127.0.0.1"]
