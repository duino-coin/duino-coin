"""Entrypoints for the gateway and worker processes."""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from ipaddress import ip_network
from pathlib import Path

import httpx
from redis.asyncio import Redis as AsyncRedis

from duco_server.config import Settings, get_settings, parse_cidrs, parse_ports
from duco_server.gateway.balance_cache import BalanceCache
from duco_server.gateway.handlers.accounts import AccountHandler
from duco_server.gateway.handlers.auth import AuthHandler
from duco_server.gateway.handlers.balance import BalanceHandler
from duco_server.gateway.handlers.history import HistoryHandler
from duco_server.gateway.handlers.misc import MiscHandler
from duco_server.gateway.handlers.pool_sync import PoolHandler
from duco_server.gateway.handlers.transfers import SendHandler
from duco_server.gateway.health import HealthServer, create_ready_check
from duco_server.gateway.pool_http import PoolSyncHttpHandler
from duco_server.gateway.ratelimit import ConnectionLimiter, RateLimiter
from duco_server.gateway.server import GatewayServer
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.db import Database
from duco_server.infra.logging_config import configure_logging
from duco_server.infra.metrics import Metrics
from duco_server.infra.pool_settlement import (
    DEFAULT_SETTLEMENT_TIMEOUT_SECONDS,
    PoolSettlementService,
)
from duco_server.infra.redis import create_redis_client
from duco_server.infra.repos.miner_sessions import MinerSessionRepository
from duco_server.infra.repos.pools import PoolsRepository
from duco_server.infra.repos.transactions import TransactionRepository
from duco_server.infra.repos.users import UserRepository
from duco_server.infra.runtime import run_async
from duco_server.infra.tls import (
    create_client_ssl_context,
    create_server_ssl_context,
)
from duco_server.workers.miner_registry import MinerRegistryWorker

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class GatewayApplication:
    """Owns the database pool, Redis client and TCP gateway listeners."""

    database: Database
    redis: AsyncRedis
    http_client: httpx.AsyncClient
    servers: tuple[GatewayServer, ...]
    health_server: HealthServer | None = None

    @classmethod
    async def create(cls, settings: Settings) -> GatewayApplication:
        """Build the gateway dependency graph for every configured port."""
        database = await Database.connect(settings.database_url)
        try:
            redis = create_redis_client(settings.redis_url)
        except Exception:
            await database.close()
            raise

        pool_ssl_context = None
        if settings.pool_tls_cafile or settings.pool_tls_certfile:
            pool_ssl_context = create_client_ssl_context(
                certfile=settings.pool_tls_certfile,
                keyfile=settings.pool_tls_keyfile,
                cafile=settings.pool_tls_cafile,
            )
        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(DEFAULT_SETTLEMENT_TIMEOUT_SECONDS),
            verify=pool_ssl_context if pool_ssl_context is not None else True,
        )
        health_server: HealthServer | None = None
        metrics = Metrics()
        try:
            server_ssl_context = None
            if settings.tls_certfile and settings.tls_keyfile:
                server_ssl_context = create_server_ssl_context(
                    certfile=settings.tls_certfile,
                    keyfile=settings.tls_keyfile,
                    client_ca=settings.tls_client_ca,
                    require_client_cert=settings.tls_require_client_cert,
                )
            users = UserRepository(database)
            transactions = TransactionRepository(database)
            pool_repository = PoolsRepository(database)
            miner_sessions = MinerSessionRepository(database)
            miner_registry = MinerRegistryWorker(
                repository=miner_sessions,
                redis=redis,
            )
            sessions = SessionStore(redis)
            rate_limiter = RateLimiter(redis)
            connection_limiter = ConnectionLimiter(redis)
            balance_cache = BalanceCache(redis)
            settlement = PoolSettlementService(
                pools=pool_repository,
                transactions=transactions,
                registry=miner_registry,
                client=http_client,
                balances=balance_cache,
            )
            trusted_proxy_networks = tuple(
                ip_network(cidr) for cidr in parse_cidrs(settings.trusted_proxy_cidrs)
            )
            if settings.health_port is not None:
                pool_http = PoolSyncHttpHandler(
                    pools=pool_repository,
                    settlement=settlement,
                    users=users,
                    curve_file=Path(settings.pool_curve_file),
                    metrics=metrics,
                    rate_limiter=rate_limiter,
                )
                health_server = HealthServer(
                    host=settings.health_host,
                    port=settings.health_port,
                    ready_check=create_ready_check(database, redis, metrics),
                    metrics=metrics,
                    extra_handler=pool_http,
                    metrics_token=settings.metrics_token,
                    trusted_proxy_networks=trusted_proxy_networks,
                )
            auth = AuthHandler(
                users=users,
                sessions=sessions,
                rate_limiter=rate_limiter,
                admin_password=settings.admin_password,
            )
            accounts = AccountHandler(
                users=users,
                sessions=sessions,
                rate_limiter=rate_limiter,
            )
            balance = BalanceHandler(
                sessions=sessions,
                users=users,
                cache=balance_cache,
            )
            send = SendHandler(
                sessions=sessions,
                transactions=transactions,
                balances=balance_cache,
                rate_limiter=rate_limiter,
            )
            history = HistoryHandler(
                users=users,
                transactions=transactions,
                rate_limiter=rate_limiter,
            )
            pools = PoolHandler(
                pools=pool_repository,
                pool_password=settings.pool_password,
                hmac_secret=settings.hmac_secret,
                require_hmac_signature=settings.pool_require_hmac,
                settlement=settlement,
                metrics=metrics,
                rate_limiter=rate_limiter,
            )
            misc = MiscHandler(server_ver=settings.server_ver)
            servers = tuple(
                GatewayServer(
                    auth=auth,
                    accounts=accounts,
                    balance=balance,
                    send=send,
                    history=history,
                    pools=pools,
                    misc=misc,
                    connection_limiter=connection_limiter,
                    port=port,
                    metrics=metrics,
                    ssl_context=server_ssl_context,
                    greeting=settings.server_ver,
                    trusted_proxy_networks=trusted_proxy_networks,
                )
                for port in parse_ports(settings.ports)
            )
        except Exception:
            await http_client.aclose()
            await redis.aclose()
            await database.close()
            raise
        return cls(
            database=database,
            redis=redis,
            http_client=http_client,
            servers=servers,
            health_server=health_server,
        )

    async def start(self) -> None:
        """Start every listener, rolling back already-started listeners on failure."""
        started: list[GatewayServer] = []
        try:
            if self.health_server is not None:
                await self.health_server.start()
            for server in self.servers:
                await server.start()
                started.append(server)
        except Exception:
            if self.health_server is not None:
                await self.health_server.close()
            await _close_servers(started)
            raise

    async def stop(self) -> None:
        """Close listeners, health server, HTTP client, database pool and Redis client."""
        await _close_servers(self.servers)
        if self.health_server is not None:
            await self.health_server.close()
        await self.http_client.aclose()
        await self.database.close()
        await self.redis.aclose()
        logger.info("gateway stopped")

    async def serve(self) -> None:
        """Start listeners and wait for SIGINT/SIGTERM before shutting down."""
        await self.start()
        try:
            await _wait_for_shutdown()
        finally:
            await self.stop()


async def _close_servers(servers: Sequence[GatewayServer]) -> None:
    if not servers:
        return
    await asyncio.gather(
        *(server.close() for server in servers),
        return_exceptions=True,
    )


async def _wait_for_shutdown() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            continue
        installed.append(sig)
    try:
        await stop.wait()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


async def run_gateway(settings: Settings) -> None:
    """Create and serve the gateway application until shutdown is requested."""
    application = await GatewayApplication.create(settings)
    await application.serve()


def main() -> None:
    """Process entrypoint for the protocol gateway."""
    settings = get_settings()
    configure_logging(
        settings.log_level,
        log_file=settings.log_file,
        redis_url=settings.redis_url,
    )
    logger.info("starting DUCO gateway", extra={"ports": settings.ports})
    if not settings.tls_certfile:
        logger.warning(
            "gateway TLS is not configured; terminate TLS in front of the gateway "
            "(Caddy routes support TLS on 2806-2815 when DUCO_DOMAIN is set)"
        )
    if settings.tls_certfile and settings.trusted_proxy_cidrs:
        logger.warning(
            "TLS_CERTFILE with TRUSTED_PROXY_CIDRS is unsupported behind a PROXY "
            "protocol sender; terminate TLS in Caddy instead"
        )
    run_async(run_gateway(settings))


if __name__ == "__main__":
    main()
