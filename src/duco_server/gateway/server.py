"""Asyncio TCP server: connection lifecycle, timeouts and graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address
from typing import Final, assert_never

from duco_server.gateway.handlers.accounts import AccountHandler
from duco_server.gateway.handlers.auth import AuthHandler
from duco_server.gateway.handlers.balance import BalanceHandler
from duco_server.gateway.handlers.history import HistoryHandler
from duco_server.gateway.handlers.misc import MiscHandler
from duco_server.gateway.handlers.pool_sync import PoolHandler
from duco_server.gateway.handlers.transfers import SendHandler
from duco_server.gateway.protocol import (
    MAX_LINE_BYTES,
    BalanceCommand,
    ChangePasswordCommand,
    Command,
    DisconnectCommand,
    JobCommand,
    LegacyWebCommand,
    LoginCommand,
    MotdCommand,
    PingCommand,
    PoolLoginAddCommand,
    PoolLoginCommand,
    PoolLoginRemoveCommand,
    PoolLogoutCommand,
    PoolSyncCommand,
    ProtocolError,
    RegisterCommand,
    SendCommand,
    TransactionsCommand,
    UserExistsCommand,
    VerCommand,
    parse_line,
)
from duco_server.gateway.ratelimit import ConnectionLimiter
from duco_server.infra.logging_config import reset_correlation_id, set_correlation_id
from duco_server.infra.metrics import Metrics

logger = logging.getLogger(__name__)

DEFAULT_HOST: Final = "0.0.0.0"  # noqa: S104 - protocol listener is configured/reached through Caddy
DEFAULT_PORT: Final = 2806
DEFAULT_IDLE_TIMEOUT_SECONDS: Final = 60.0
DEFAULT_COMMAND_TIMEOUT_SECONDS: Final = 30.0
COMMAND_LINE_GRACE_SECONDS: Final = 0.05
CONNECTION_RENEW_SECONDS: Final = 30.0
PROXY_HEADER_TIMEOUT_SECONDS: Final = 5.0
TrustedNetwork = IPv4Network | IPv6Network
PROTOCOL_ERROR_RESPONSE: Final = "NO,Invalid request"
INTERNAL_ERROR_RESPONSE: Final = "NO,Internal server error"
TOO_MANY_CONNECTIONS_RESPONSE: Final = "NO,Too many connections"
UPDATE_MINER_RESPONSE: Final = "BAD,Update your miner"

_COMMAND_METRIC_NAMES: Final = {
    LoginCommand: "LOGI",
    RegisterCommand: "REGI",
    ChangePasswordCommand: "CHGP",
    BalanceCommand: "BALA",
    SendCommand: "SEND",
    UserExistsCommand: "UEXI",
    TransactionsCommand: "GTXL",
    PoolLoginCommand: "PoolLogin",
    PoolLogoutCommand: "PoolLogout",
    PoolSyncCommand: "PoolSync",
    PoolLoginAddCommand: "PoolLoginAdd",
    PoolLoginRemoveCommand: "PoolLoginRemove",
    VerCommand: "VER",
    PingCommand: "PING",
    MotdCommand: "MOTD",
    JobCommand: "JOB",
    DisconnectCommand: "DISC",
    LegacyWebCommand: "LEGACY",
}


@dataclass(frozen=True, slots=True)
class _DispatchResult:
    response: str
    new_session_token: str | None = None
    new_pool_identifier: str | None = None
    clear_pool_identifier: bool = False


class GatewayServer:
    """Accept TCP connections and dispatch parsed protocol commands to handlers."""

    def __init__(
        self,
        *,
        auth: AuthHandler,
        accounts: AccountHandler,
        balance: BalanceHandler,
        send: SendHandler,
        history: HistoryHandler,
        pools: PoolHandler,
        misc: MiscHandler,
        connection_limiter: ConnectionLimiter,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
        metrics: Metrics | None = None,
        ssl_context: ssl.SSLContext | None = None,
        greeting: str | None = None,
        trusted_proxy_networks: tuple[TrustedNetwork, ...] = (),
    ) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        if idle_timeout <= 0:
            raise ValueError("idle timeout must be positive")
        if command_timeout <= 0:
            raise ValueError("command timeout must be positive")
        if greeting is not None and (
            not greeting or any(ord(char) < 32 or ord(char) == 127 for char in greeting)
        ):
            raise ValueError("greeting must be a non-empty single line")
        self._auth = auth
        self._accounts = accounts
        self._balance = balance
        self._send = send
        self._history = history
        self._pools = pools
        self._misc = misc
        self._connection_limiter = connection_limiter
        self._host = host
        self._port = port
        self._idle_timeout = idle_timeout
        self._command_timeout = command_timeout
        self._metrics = metrics
        self._ssl_context = ssl_context
        self._greeting = greeting
        self._trusted_proxy_networks = trusted_proxy_networks
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> asyncio.Server:
        """Start listening for protocol connections."""
        if self._server is not None:
            raise RuntimeError("gateway server is already started")
        if self._ssl_context is not None:
            self._server = await asyncio.start_server(
                self._on_client_connected,
                host=self._host,
                port=self._port,
                limit=MAX_LINE_BYTES + 2,
                ssl=self._ssl_context,
            )
        else:
            self._server = await asyncio.start_server(
                self._on_client_connected,
                host=self._host,
                port=self._port,
                limit=MAX_LINE_BYTES + 2,
            )
        return self._server

    async def serve_forever(self) -> None:
        """Start if needed and serve until the listener is closed."""
        server = self._server
        if server is None:
            server = await self.start()
        await server.serve_forever()

    async def close(self) -> None:
        """Close clients first, then stop accepting and wait for their tasks."""
        for writer in list(self._writers):
            with suppress(Exception):
                if not writer.is_closing():
                    writer.close()
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        tasks = list(self._tasks)
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=5.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with suppress(BaseException):
                    task.result()

    def _on_client_connected(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self.handle_connection(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Process one client connection until EOF, timeout or protocol failure."""
        correlation_token = set_correlation_id()
        peer_ip = _peer_ip(writer)
        if self._is_trusted_proxy(peer_ip):
            try:
                proxied_ip = await asyncio.wait_for(
                    _read_proxy_protocol_ip(reader),
                    timeout=PROXY_HEADER_TIMEOUT_SECONDS,
                )
            except (TimeoutError, ValueError, asyncio.IncompleteReadError, OSError):
                await _close_writer(writer)
                reset_correlation_id(correlation_token)
                return
            if proxied_ip is not None:
                peer_ip = proxied_ip
        if not await self._connection_limiter.acquire(peer_ip):
            if self._metrics is not None:
                self._metrics.record_error("gateway", "too_many_connections")
            await self._safe_write(writer, TOO_MANY_CONNECTIONS_RESPONSE)
            await _close_writer(writer)
            reset_correlation_id(correlation_token)
            return

        renew_slot = getattr(self._connection_limiter, "renew", None)
        renew_task: asyncio.Task[None] | None = None
        if callable(renew_slot):
            renew_task = asyncio.create_task(self._renew_connection_slot(peer_ip))
        self._writers.add(writer)
        if self._metrics is not None:
            self._metrics.connection_opened()
        logger.info(
            "client connected",
            extra={"component": "gateway", "peer_ip": peer_ip, "port": self._port},
        )
        session_token: str | None = None
        pool_identifier: str | None = None
        pending = bytearray()
        try:
            if self._greeting is not None and not await self._safe_write(
                writer,
                self._greeting,
            ):
                return
            while True:
                try:
                    raw_line = await self._read_raw_line(reader, pending)
                except TimeoutError:
                    break
                except ValueError:
                    await self._safe_write(writer, PROTOCOL_ERROR_RESPONSE)
                    break
                except (ConnectionError, OSError):
                    break
                if not raw_line:
                    break

                try:
                    command = parse_line(raw_line)
                except ProtocolError:
                    if not await self._safe_write(writer, PROTOCOL_ERROR_RESPONSE):
                        break
                    continue

                command_name = _command_metric_name(command)
                started_at = time.perf_counter()
                try:
                    dispatched = await asyncio.wait_for(
                        self._dispatch(
                            command,
                            session_token=session_token,
                            pool_identifier=pool_identifier,
                            ip_addr=peer_ip,
                        ),
                        timeout=self._command_timeout,
                    )
                except TimeoutError:
                    if self._metrics is not None:
                        self._metrics.observe_command(
                            command_name,
                            outcome="timeout",
                            duration_seconds=time.perf_counter() - started_at,
                        )
                        self._metrics.record_error("gateway", "command_timeout")
                    logger.warning("protocol command timed out")
                    await self._safe_write(writer, INTERNAL_ERROR_RESPONSE)
                    break
                except Exception:
                    if self._metrics is not None:
                        self._metrics.observe_command(
                            command_name,
                            outcome="error",
                            duration_seconds=time.perf_counter() - started_at,
                        )
                        self._metrics.record_error("gateway", "handler_error")
                    logger.exception("unhandled protocol handler error")
                    await self._safe_write(writer, INTERNAL_ERROR_RESPONSE)
                    break
                if self._metrics is not None:
                    self._metrics.observe_command(
                        command_name,
                        outcome="ok",
                        duration_seconds=time.perf_counter() - started_at,
                    )

                if dispatched.new_session_token is not None:
                    if session_token is not None and session_token != dispatched.new_session_token:
                        await self._revoke_session(session_token)
                    session_token = dispatched.new_session_token
                if dispatched.clear_pool_identifier:
                    pool_identifier = None
                if dispatched.new_pool_identifier is not None:
                    pool_identifier = dispatched.new_pool_identifier

                if not await self._safe_write(writer, dispatched.response):
                    break
        finally:
            if renew_task is not None:
                renew_task.cancel()
                with suppress(asyncio.CancelledError):
                    await renew_task
            if session_token is not None:
                await self._revoke_session(session_token)
            self._writers.discard(writer)
            with suppress(Exception):
                await self._connection_limiter.release(peer_ip)
            if self._metrics is not None:
                self._metrics.connection_closed()
            logger.info(
                "client disconnected",
                extra={"component": "gateway", "peer_ip": peer_ip, "port": self._port},
            )
            await _close_writer(writer)
            reset_correlation_id(correlation_token)

    def _is_trusted_proxy(self, peer_ip: str) -> bool:
        if not self._trusted_proxy_networks or peer_ip == "unknown":
            return False
        try:
            address = ip_address(peer_ip)
        except ValueError:
            return False
        return any(address in network for network in self._trusted_proxy_networks)

    async def _renew_connection_slot(self, peer_ip: str) -> None:
        renew = getattr(self._connection_limiter, "renew", None)
        if not callable(renew):
            return
        while True:
            await asyncio.sleep(CONNECTION_RENEW_SECONDS)
            try:
                if not await renew(peer_ip):
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("failed to renew connection slot", exc_info=True)
                return

    async def _read_raw_line(
        self,
        reader: asyncio.StreamReader,
        pending: bytearray,
    ) -> bytes:
        """Read a newline-terminated line, also accepting complete unterminated commands."""
        read = getattr(reader, "read", None)
        if not callable(read):
            return await asyncio.wait_for(reader.readline(), timeout=self._idle_timeout)
        while True:
            newline_index = pending.find(b"\n")
            if newline_index >= 0:
                line = bytes(pending[: newline_index + 1])
                del pending[: newline_index + 1]
                return line
            timeout = COMMAND_LINE_GRACE_SECONDS if pending else self._idle_timeout
            try:
                chunk = await asyncio.wait_for(read(MAX_LINE_BYTES + 2), timeout=timeout)
            except TimeoutError:
                if pending:
                    if _allows_unterminated_line(pending):
                        line = bytes(pending)
                        pending.clear()
                        return line
                    pending.clear()
                    continue
                return b""
            if not chunk:
                if pending and _allows_unterminated_line(pending):
                    line = bytes(pending)
                    pending.clear()
                    return line
                return b""
            pending.extend(chunk)
            if len(pending) > MAX_LINE_BYTES + 2 and b"\n" not in pending:
                line = bytes(pending)
                pending.clear()
                return line

    async def _dispatch(
        self,
        command: Command,
        *,
        session_token: str | None,
        pool_identifier: str | None,
        ip_addr: str,
    ) -> _DispatchResult:
        if isinstance(command, LoginCommand):
            result = await self._auth.handle_login(command, ip_addr=ip_addr)
            return _DispatchResult(
                response=result.response,
                new_session_token=result.token,
            )
        if isinstance(command, RegisterCommand):
            register_result = await self._accounts.handle_register(command, ip_addr=ip_addr)
            return _DispatchResult(response=register_result.response)
        if isinstance(command, ChangePasswordCommand):
            change_result = await self._accounts.handle_change_password(
                command,
                session_token=session_token,
            )
            return _DispatchResult(response=change_result.response)
        if isinstance(command, BalanceCommand):
            balance_result = await self._balance.handle_balance(
                command,
                session_token=session_token,
            )
            return _DispatchResult(response=balance_result.response)
        if isinstance(command, SendCommand):
            send_result = await self._send.handle_send(
                command,
                session_token=session_token,
                ip_addr=ip_addr,
            )
            return _DispatchResult(response=send_result.response)
        if isinstance(command, UserExistsCommand):
            return _DispatchResult(response=await self._history.handle_user_exists(command))
        if isinstance(command, TransactionsCommand):
            return _DispatchResult(response=await self._history.handle_transactions(command))
        if isinstance(command, PoolLoginCommand):
            login_result = await self._pools.handle_login(command, ip_addr=ip_addr)
            return _DispatchResult(
                response=login_result.response,
                new_pool_identifier=login_result.identifier,
            )
        if isinstance(command, PoolLogoutCommand):
            logout_response = await self._pools.handle_logout(
                command,
                pool_identifier=pool_identifier,
                ip_addr=ip_addr,
            )
            return _DispatchResult(
                response=logout_response,
                clear_pool_identifier=logout_response == "LogoutOK",
            )
        if isinstance(command, PoolSyncCommand):
            return _DispatchResult(
                response=await self._pools.handle_sync(
                    command,
                    pool_identifier=pool_identifier,
                    ip_addr=ip_addr,
                )
            )
        if isinstance(command, PoolLoginAddCommand):
            return _DispatchResult(response=await self._pools.handle_add(command, ip_addr=ip_addr))
        if isinstance(command, PoolLoginRemoveCommand):
            return _DispatchResult(
                response=await self._pools.handle_remove(command, ip_addr=ip_addr)
            )
        if isinstance(command, VerCommand):
            return _DispatchResult(response=self._misc.handle_ver())
        if isinstance(command, PingCommand):
            return _DispatchResult(response=self._misc.handle_ping())
        if isinstance(command, MotdCommand):
            return _DispatchResult(response=self._misc.handle_motd())
        if isinstance(command, JobCommand):
            return _DispatchResult(response=UPDATE_MINER_RESPONSE)
        if isinstance(command, LegacyWebCommand):
            if command.name in {"WRAP", "UNWRAP"}:
                if session_token is None:
                    return _DispatchResult(response="NO,Not logged in")
                if command.name == "WRAP":
                    return _DispatchResult(response="NO,Use the web wallet")
                return _DispatchResult(response="NO,Wrapper is disabled")
            return _DispatchResult(response="Not allowed")
        if isinstance(command, DisconnectCommand):
            disconnect_result = await self._auth.handle_disconnect(
                command,
                ip_addr=ip_addr,
            )
            return _DispatchResult(response=disconnect_result.response)
        assert_never(command)

    async def _revoke_session(self, token: str) -> None:
        try:
            await self._auth.revoke_session(token)
        except Exception:
            if self._metrics is not None:
                self._metrics.record_error("gateway", "revoke_session")
            logger.exception("failed to revoke session token")

    async def _safe_write(
        self,
        writer: asyncio.StreamWriter,
        response: str,
    ) -> bool:
        try:
            # Legacy Server.send_data sends the response without a trailing newline;
            # duco-pools-rs compares replies by exact equality (`LoginOK`, `LogoutOK`).
            writer.write(response.encode())
            await writer.drain()
        except (ConnectionError, OSError):
            return False
        return True


def _allows_unterminated_line(pending: bytes | bytearray) -> bool:
    """Only legacy pool login/logout may omit the trailing newline."""
    data = bytes(pending)
    return data.startswith((b"PoolLogin,", b"PoolLogout,"))


async def _read_proxy_protocol_ip(reader: asyncio.StreamReader) -> str | None:
    """Parse a HAProxy PROXY protocol v1 header and return the real client IP."""
    raw = await reader.readline()
    if not raw:
        raise ValueError("missing PROXY header")
    text = raw.decode("latin-1").strip()
    parts = text.split(" ")
    if len(parts) < 2 or parts[0] != "PROXY":
        raise ValueError("invalid PROXY header")
    if parts[1] == "UNKNOWN":
        return None
    if parts[1] not in ("TCP4", "TCP6") or len(parts) != 6:
        raise ValueError("invalid PROXY header")
    try:
        return str(ip_address(parts[2]))
    except ValueError as exc:
        raise ValueError("invalid PROXY source address") from exc


def _command_metric_name(command: Command) -> str:
    return _COMMAND_METRIC_NAMES.get(type(command), type(command).__name__)


def _peer_ip(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername")
    if isinstance(peer, tuple) and peer and isinstance(peer[0], str):
        return peer[0]
    return "unknown"


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    with suppress(Exception):
        if not writer.is_closing():
            writer.close()
    with suppress(Exception):
        await writer.wait_closed()
