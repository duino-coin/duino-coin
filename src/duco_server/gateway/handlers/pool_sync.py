"""Pool management handlers: PoolLogin, PoolLoginAdd and PoolLoginRemove."""

import hmac
from typing import Final

from pydantic import SecretStr

from duco_server.gateway.protocol import (
    PoolLoginAddCommand,
    PoolLoginCommand,
    PoolLoginRemoveCommand,
)
from duco_server.infra.repos.pools import PoolRegistrationOutcome, PoolsRepository

MIN_POOL_VERSION: Final = 0.3
POOL_LOGIN_OK_RESPONSE: Final = "LoginOK"
POOL_LOGIN_FAILED_RESPONSE: Final = "LoginFailed"
POOL_IDENTIFIER_NOT_FOUND_RESPONSE: Final = "NO,Identifier not found"
POOL_IDENTIFIER_EXISTS_RESPONSE: Final = "NO,Identifier already exists"
POOL_REMOVE_OK_RESPONSE: Final = "DeletedOK"
POOL_AUTH_FAILED_RESPONSE: Final = "NO,Password Incorrect"
POOL_MANAGEMENT_DISABLED_RESPONSE: Final = "NO,Pool management disabled"


class PoolHandler:
    """Handle pool login and password-protected pool list management."""

    def __init__(
        self,
        *,
        pools: PoolsRepository,
        pool_password: SecretStr | None = None,
    ) -> None:
        self._pools = pools
        self._pool_password = pool_password

    async def handle_login(self, command: PoolLoginCommand) -> str:
        """Mark a registered pool online when its protocol version is supported."""
        if command.payload.version < MIN_POOL_VERSION:
            return POOL_LOGIN_FAILED_RESPONSE
        updated = await self._pools.login_pool(
            identifier=command.payload.identifier,
            host=command.payload.host,
            port=command.payload.port,
        )
        if not updated:
            return POOL_IDENTIFIER_NOT_FOUND_RESPONSE
        return POOL_LOGIN_OK_RESPONSE

    async def handle_add(self, command: PoolLoginAddCommand) -> str:
        """Register a new pool after verifying the shared management secret."""
        error = self._management_error(command.password)
        if error is not None:
            return error
        outcome = await self._pools.add_pool(
            identifier=command.payload.identifier,
            name=command.payload.name,
            host=command.payload.host,
            port=command.payload.port,
            hidden=command.payload.hidden,
        )
        if outcome is PoolRegistrationOutcome.ALREADY_EXISTS:
            return POOL_IDENTIFIER_EXISTS_RESPONSE
        return POOL_LOGIN_OK_RESPONSE

    async def handle_remove(self, command: PoolLoginRemoveCommand) -> str:
        """Delete a pool after verifying the shared management secret."""
        error = self._management_error(command.password)
        if error is not None:
            return error
        removed = await self._pools.remove_pool(command.identifier)
        if not removed:
            return POOL_IDENTIFIER_NOT_FOUND_RESPONSE
        return POOL_REMOVE_OK_RESPONSE

    def _management_error(self, supplied: str) -> str | None:
        if self._pool_password is None:
            return POOL_MANAGEMENT_DISABLED_RESPONSE
        expected = self._pool_password.get_secret_value().encode("utf-8")
        if not hmac.compare_digest(supplied.encode("utf-8"), expected):
            return POOL_AUTH_FAILED_RESPONSE
        return None
