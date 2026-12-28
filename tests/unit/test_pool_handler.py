"""Tests for pool login and management handlers."""

from dataclasses import dataclass, field
from typing import Any

import pytest
from pydantic import SecretStr

from duco_server.gateway.handlers.pool_sync import (
    MIN_POOL_VERSION,
    POOL_AUTH_FAILED_RESPONSE,
    POOL_IDENTIFIER_EXISTS_RESPONSE,
    POOL_IDENTIFIER_NOT_FOUND_RESPONSE,
    POOL_LOGIN_FAILED_RESPONSE,
    POOL_LOGIN_OK_RESPONSE,
    POOL_MANAGEMENT_DISABLED_RESPONSE,
    POOL_REMOVE_OK_RESPONSE,
    PoolHandler,
)
from duco_server.gateway.protocol import (
    PoolLoginAddCommand,
    PoolLoginAddPayload,
    PoolLoginCommand,
    PoolLoginPayload,
    PoolLoginRemoveCommand,
)
from duco_server.infra.repos.pools import PoolRegistrationOutcome

POOL_SECRET = "pool-secret"


@dataclass
class FakePools:
    """Pools repository fake recording management calls."""

    login_result: bool = True
    add_outcome: PoolRegistrationOutcome = PoolRegistrationOutcome.CREATED
    remove_result: bool = True
    login_calls: list[dict[str, Any]] = field(default_factory=list)
    add_calls: list[dict[str, Any]] = field(default_factory=list)
    remove_calls: list[str] = field(default_factory=list)

    async def login_pool(self, *, identifier: str, host: str, port: int) -> bool:
        self.login_calls.append({"identifier": identifier, "host": host, "port": port})
        return self.login_result

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool,
    ) -> PoolRegistrationOutcome:
        self.add_calls.append(
            {
                "identifier": identifier,
                "name": name,
                "host": host,
                "port": port,
                "hidden": hidden,
            }
        )
        return self.add_outcome

    async def remove_pool(self, identifier: str) -> bool:
        self.remove_calls.append(identifier)
        return self.remove_result


def _handler(
    *,
    pools: FakePools | None = None,
    pool_password: str | None = POOL_SECRET,
) -> tuple[PoolHandler, FakePools]:
    repository = pools or FakePools()
    secret = SecretStr(pool_password) if pool_password is not None else None
    handler = PoolHandler(
        pools=repository,  # type: ignore[arg-type]
        pool_password=secret,
    )
    return handler, repository


def _login_command(
    *,
    version: float = 4.0,
    identifier: str = "pool-1",
    host: str = "127.0.0.1",
    port: int = 2811,
) -> PoolLoginCommand:
    return PoolLoginCommand(
        payload=PoolLoginPayload(
            host=host,
            port=port,
            identifier=identifier,
            name="Pool One",
            version=version,
        )
    )


def _add_command(
    *,
    password: str = POOL_SECRET,
    identifier: str = "pool-1",
) -> PoolLoginAddCommand:
    return PoolLoginAddCommand(
        password=password,
        payload=PoolLoginAddPayload(
            host="pool.example",
            port=2811,
            identifier=identifier,
            name="Pool One",
            hidden=True,
        ),
    )


async def test_pool_login_updates_existing_pool() -> None:
    handler, pools = _handler()

    response = await handler.handle_login(_login_command(version=MIN_POOL_VERSION))

    assert response == POOL_LOGIN_OK_RESPONSE
    assert pools.login_calls == [{"identifier": "pool-1", "host": "127.0.0.1", "port": 2811}]


async def test_pool_login_rejects_old_pool_version_without_lookup() -> None:
    handler, pools = _handler()

    response = await handler.handle_login(_login_command(version=0.29))

    assert response == POOL_LOGIN_FAILED_RESPONSE
    assert pools.login_calls == []


async def test_pool_login_reports_unknown_identifier() -> None:
    pools = FakePools(login_result=False)
    handler, _ = _handler(pools=pools)

    response = await handler.handle_login(_login_command(identifier="missing"))

    assert response == POOL_IDENTIFIER_NOT_FOUND_RESPONSE


async def test_pool_login_add_is_disabled_without_configured_secret() -> None:
    handler, pools = _handler(pool_password=None)

    response = await handler.handle_add(_add_command())

    assert response == POOL_MANAGEMENT_DISABLED_RESPONSE
    assert pools.add_calls == []


@pytest.mark.parametrize(
    ("raw_command", "handler_secret", "expected_response"),
    [
        (_add_command(password="wrong"), POOL_SECRET, POOL_AUTH_FAILED_RESPONSE),
        (
            PoolLoginRemoveCommand(password="wrong", identifier="pool-1"),
            POOL_SECRET,
            POOL_AUTH_FAILED_RESPONSE,
        ),
        (
            PoolLoginRemoveCommand(password=POOL_SECRET, identifier="pool-1"),
            None,
            POOL_MANAGEMENT_DISABLED_RESPONSE,
        ),
    ],
)
async def test_pool_management_rejects_invalid_or_disabled_secret(
    raw_command: PoolLoginAddCommand | PoolLoginRemoveCommand,
    handler_secret: str | None,
    expected_response: str,
) -> None:
    handler, pools = _handler(pool_password=handler_secret)

    if isinstance(raw_command, PoolLoginAddCommand):
        response = await handler.handle_add(raw_command)
    else:
        response = await handler.handle_remove(raw_command)

    assert response == expected_response
    assert pools.add_calls == []
    assert pools.remove_calls == []


async def test_pool_login_add_registers_pool() -> None:
    handler, pools = _handler()

    response = await handler.handle_add(_add_command())

    assert response == POOL_LOGIN_OK_RESPONSE
    assert pools.add_calls == [
        {
            "identifier": "pool-1",
            "name": "Pool One",
            "host": "pool.example",
            "port": 2811,
            "hidden": True,
        }
    ]


async def test_pool_login_add_reports_duplicate_identifier() -> None:
    pools = FakePools(add_outcome=PoolRegistrationOutcome.ALREADY_EXISTS)
    handler, _ = _handler(pools=pools)

    response = await handler.handle_add(_add_command())

    assert response == POOL_IDENTIFIER_EXISTS_RESPONSE


async def test_pool_login_remove_deletes_pool() -> None:
    handler, pools = _handler()
    command = PoolLoginRemoveCommand(password="pool-secret", identifier="pool-1")

    response = await handler.handle_remove(command)

    assert response == POOL_REMOVE_OK_RESPONSE
    assert pools.remove_calls == ["pool-1"]


async def test_pool_login_remove_reports_unknown_identifier() -> None:
    pools = FakePools(remove_result=False)
    handler, _ = _handler(pools=pools)
    command = PoolLoginRemoveCommand(password="pool-secret", identifier="missing")

    response = await handler.handle_remove(command)

    assert response == POOL_IDENTIFIER_NOT_FOUND_RESPONSE
