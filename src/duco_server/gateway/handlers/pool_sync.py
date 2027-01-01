"""Pool handlers: PoolLogin, PoolLoginAdd, PoolLoginRemove and PoolSync."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, SecretStr

from duco_server.domain.pools import (
    InvalidPoolHostError,
    InvalidPoolIdentifierError,
    InvalidPoolNameError,
    InvalidPoolPortError,
    build_pool_registration_request,
    hash_pool_secret,
    verify_pool_secret,
    verify_pool_signature,
)
from duco_server.gateway.protocol import (
    PoolLoginAddCommand,
    PoolLoginCommand,
    PoolLoginRemoveCommand,
    PoolLogoutCommand,
    PoolSyncCommand,
)
from duco_server.gateway.ratelimit import (
    DEFAULT_POOL_SYNC_POLICY,
    RateLimitPolicy,
    pool_rate_identity,
)
from duco_server.infra.repos.pools import PoolRegistrationOutcome, PoolsRepository

if TYPE_CHECKING:
    from duco_server.gateway.ratelimit import RateLimiter
    from duco_server.infra.metrics import Metrics
    from duco_server.infra.pool_settlement import PoolSettlementService

logger = logging.getLogger(__name__)

MIN_POOL_VERSION: Final = 0.3
POOL_LOGIN_OK_RESPONSE: Final = "LoginOK"
POOL_LOGIN_FAILED_RESPONSE: Final = "LoginFailed"
POOL_IDENTIFIER_NOT_FOUND_RESPONSE: Final = "NO,Identifier not found"
POOL_IDENTIFIER_EXISTS_RESPONSE: Final = "NO,Identifier already exists"
POOL_REMOVE_OK_RESPONSE: Final = "DeletedOK"
POOL_SYNC_OK_RESPONSE: Final = "SyncOK"
POOL_SYNC_NO_POOL_RESPONSE: Final = "No PoolID provided"
POOL_AUTH_FAILED_RESPONSE: Final = "NO,Password Incorrect"
POOL_MANAGEMENT_DISABLED_RESPONSE: Final = "NO,Pool management disabled"
POOL_INVALID_SIGNATURE_RESPONSE: Final = "NO,Invalid signature"
POOL_INVALID_DATA_RESPONSE: Final = "NO,Invalid pool data"
POOL_SETTLEMENT_FAILED_RESPONSE: Final = "NO,Settlement failed"
POOL_LOGOUT_NOT_LOGGED_IN_RESPONSE: Final = "NO,Not logged in"
POOL_LOGOUT_OK_RESPONSE: Final = "LogoutOK"
POOL_RATE_LIMITED_RESPONSE: Final = "NO,Too many attempts, try again later"


@dataclass(frozen=True, slots=True)
class PoolLoginResult:
    """Protocol response and bound pool identifier for a PoolLogin request."""

    response: str
    identifier: str | None = None


class PoolHandler:
    """Handle pool login, sync and password-protected pool list management."""

    def __init__(
        self,
        *,
        pools: PoolsRepository,
        pool_password: SecretStr | None = None,
        hmac_secret: SecretStr | None = None,
        require_hmac_signature: bool = False,
        settlement: PoolSettlementService | None = None,
        metrics: Metrics | None = None,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self._pools = pools
        self._pool_password = pool_password
        self._hmac_secret = hmac_secret
        self._require_hmac_signature = require_hmac_signature
        self._settlement = settlement
        self._metrics = metrics
        self._rate_limiter = rate_limiter

    async def handle_login(
        self,
        command: PoolLoginCommand,
        *,
        ip_addr: str | None = None,
    ) -> PoolLoginResult:
        """Mark a registered pool online when its protocol version is supported."""
        limited = await self._check_ip_limit(ip_addr)
        if limited is not None:
            return PoolLoginResult(response=limited)
        payload = command.payload
        pool_limited = await self._check_pool_limit(
            "pool_login",
            payload.identifier,
            DEFAULT_POOL_SYNC_POLICY,
        )
        if pool_limited is not None:
            return PoolLoginResult(response=pool_limited)
        auth_lookup = getattr(self._pools, "get_pool_auth", None)
        if callable(auth_lookup):
            auth = await auth_lookup(payload.identifier)
            if auth is None:
                return PoolLoginResult(response=POOL_IDENTIFIER_NOT_FOUND_RESPONSE)
            if auth.secret_hash is not None:
                if not payload.secret or not verify_pool_secret(payload.secret, auth.secret_hash):
                    return PoolLoginResult(response=POOL_AUTH_FAILED_RESPONSE)
                if payload.signature is None or not self._signature_ok_with_key(
                    payload,
                    payload.secret,
                ):
                    return PoolLoginResult(response=POOL_INVALID_SIGNATURE_RESPONSE)
            elif not self._signature_ok(payload):
                return PoolLoginResult(response=POOL_INVALID_SIGNATURE_RESPONSE)
        elif not self._signature_ok(payload):
            return PoolLoginResult(response=POOL_INVALID_SIGNATURE_RESPONSE)
        if payload.version < MIN_POOL_VERSION:
            return PoolLoginResult(response=POOL_LOGIN_FAILED_RESPONSE)
        updated = await self._pools.login_pool(
            identifier=payload.identifier,
            host=payload.host,
            port=payload.port,
        )
        if not updated:
            return PoolLoginResult(response=POOL_IDENTIFIER_NOT_FOUND_RESPONSE)
        return PoolLoginResult(
            response=POOL_LOGIN_OK_RESPONSE,
            identifier=payload.identifier,
        )

    async def handle_sync(
        self,
        command: PoolSyncCommand,
        *,
        pool_identifier: str | None,
        ip_addr: str | None = None,
    ) -> str:
        """Record pool telemetry and block increase for the connection's pool."""
        if pool_identifier is None:
            return POOL_SYNC_NO_POOL_RESPONSE
        limited = await self._check_ip_limit(ip_addr)
        if limited is not None:
            return limited
        pool_limited = await self._check_pool_limit(
            "pool_sync",
            pool_identifier,
            DEFAULT_POOL_SYNC_POLICY,
        )
        if pool_limited is not None:
            return pool_limited
        payload = command.payload
        auth_lookup = getattr(self._pools, "get_pool_auth", None)
        auth = await auth_lookup(pool_identifier) if callable(auth_lookup) else None
        if auth is not None and auth.secret_hash is not None:
            if not payload.secret or not verify_pool_secret(payload.secret, auth.secret_hash):
                return POOL_AUTH_FAILED_RESPONSE
            if payload.signature is None or not self._signature_ok_with_key(
                payload,
                payload.secret,
            ):
                return POOL_INVALID_SIGNATURE_RESPONSE
        elif not self._signature_ok(payload):
            return POOL_INVALID_SIGNATURE_RESPONSE
        pool_name = await self._pool_name(pool_identifier)
        if payload.post and self._settlement is not None:
            try:
                await self._settlement.settle(pool_identifier)
            except Exception:
                logger.exception("pool settlement failed for %s", pool_name)
                return POOL_SETTLEMENT_FAILED_RESPONSE
        updated = await self._pools.record_sync(
            identifier=pool_identifier,
            cpu=payload.cpu,
            ram=payload.ram,
            connections=payload.connections,
            block_increase=payload.blocks.block_increase,
        )
        if not updated:
            return POOL_IDENTIFIER_NOT_FOUND_RESPONSE
        if self._metrics is not None:
            self._metrics.record_pool_sync(pool_name)
        return POOL_SYNC_OK_RESPONSE

    async def handle_logout(
        self,
        command: PoolLogoutCommand,
        *,
        pool_identifier: str | None = None,
        ip_addr: str | None = None,
    ) -> str:
        """Mark the connection's pool offline; identifiers are not bearer tokens for logout."""
        if pool_identifier is None or pool_identifier != command.identifier:
            return POOL_LOGOUT_NOT_LOGGED_IN_RESPONSE
        limited = await self._check_ip_limit(ip_addr)
        if limited is not None:
            return limited
        logged_out = await self._pools.logout_pool(command.identifier)
        if not logged_out:
            return POOL_IDENTIFIER_NOT_FOUND_RESPONSE
        return POOL_LOGOUT_OK_RESPONSE

    async def handle_add(
        self,
        command: PoolLoginAddCommand,
        *,
        ip_addr: str | None = None,
    ) -> str:
        """Register a new pool after verifying the shared management secret."""
        limited = await self._check_management_limit(ip_addr)
        if limited is not None:
            return limited
        error = self._management_error(command.password)
        if error is not None:
            return error
        if not self._signature_ok(command.payload):
            return POOL_INVALID_SIGNATURE_RESPONSE
        try:
            request = build_pool_registration_request(
                identifier=command.payload.identifier,
                name=command.payload.name,
                host=command.payload.host,
                port=command.payload.port,
                hidden=command.payload.hidden,
            )
        except (
            InvalidPoolHostError,
            InvalidPoolIdentifierError,
            InvalidPoolNameError,
            InvalidPoolPortError,
        ):
            return POOL_INVALID_DATA_RESPONSE
        if command.payload.secret is None:
            return POOL_INVALID_DATA_RESPONSE
        outcome = await self._pools.add_pool(
            identifier=request.identifier,
            name=request.name,
            host=request.host,
            port=request.port,
            hidden=request.hidden,
            secret_hash=hash_pool_secret(command.payload.secret),
        )
        if outcome is PoolRegistrationOutcome.ALREADY_EXISTS:
            return POOL_IDENTIFIER_EXISTS_RESPONSE
        return POOL_LOGIN_OK_RESPONSE

    async def _pool_name(self, identifier: str) -> str:
        getter = getattr(self._pools, "get_pool_name", None)
        if callable(getter):
            name = await getter(identifier)
            if name:
                return str(name)
        return "unknown"

    async def handle_remove(
        self,
        command: PoolLoginRemoveCommand,
        *,
        ip_addr: str | None = None,
    ) -> str:
        """Delete a pool after verifying the shared management secret."""
        limited = await self._check_management_limit(ip_addr)
        if limited is not None:
            return limited
        error = self._management_error(command.password)
        if error is not None:
            return error
        removed = await self._pools.remove_pool(command.identifier)
        if not removed:
            return POOL_IDENTIFIER_NOT_FOUND_RESPONSE
        return POOL_REMOVE_OK_RESPONSE

    async def _check_pool_limit(
        self,
        scope: str,
        identifier: str,
        policy: RateLimitPolicy,
    ) -> str | None:
        if self._rate_limiter is None:
            return None
        limited = await self._rate_limiter.check(
            scope,
            pool_rate_identity(identifier),
            policy=policy,
        )
        if not limited.allowed:
            return POOL_RATE_LIMITED_RESPONSE
        return None

    def _signature_ok(self, payload: BaseModel) -> bool:
        if self._hmac_secret is None:
            return True
        signature = getattr(payload, "signature", None)
        if signature is None:
            return not self._require_hmac_signature
        return self._signature_ok_with_key(payload, self._hmac_secret.get_secret_value())

    def _signature_ok_with_key(self, payload: BaseModel, key: str) -> bool:
        unsigned = payload.model_dump(
            by_alias=True,
            exclude={"signature"},
            mode="json",
        )
        signature = getattr(payload, "signature", None)
        if not isinstance(signature, str):
            return False
        return verify_pool_signature(unsigned, signature, key)

    async def _check_management_limit(self, ip_addr: str | None) -> str | None:
        return await self._check_ip_limit(ip_addr)

    async def _check_ip_limit(self, ip_addr: str | None) -> str | None:
        if self._rate_limiter is None or not ip_addr:
            return None
        result = await self._rate_limiter.check_ip(ip_addr)
        if not result.allowed:
            return POOL_RATE_LIMITED_RESPONSE
        return None

    def _management_error(self, supplied: str) -> str | None:
        if self._pool_password is None:
            return POOL_MANAGEMENT_DISABLED_RESPONSE
        expected = self._pool_password.get_secret_value().encode("utf-8")
        if not hmac.compare_digest(supplied.encode("utf-8"), expected):
            return POOL_AUTH_FAILED_RESPONSE
        return None
