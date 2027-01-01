"""Tests for pool login and management handlers."""

from dataclasses import dataclass, field
from typing import Any

import pytest
from pydantic import SecretStr

from duco_server.domain.pools import sign_pool_payload
from duco_server.gateway.handlers import pool_sync as pool_sync_module
from duco_server.gateway.handlers.pool_sync import (
    MIN_POOL_VERSION,
    POOL_AUTH_FAILED_RESPONSE,
    POOL_IDENTIFIER_EXISTS_RESPONSE,
    POOL_IDENTIFIER_NOT_FOUND_RESPONSE,
    POOL_INVALID_SIGNATURE_RESPONSE,
    POOL_LOGIN_FAILED_RESPONSE,
    POOL_LOGIN_OK_RESPONSE,
    POOL_LOGOUT_OK_RESPONSE,
    POOL_MANAGEMENT_DISABLED_RESPONSE,
    POOL_RATE_LIMITED_RESPONSE,
    POOL_REMOVE_OK_RESPONSE,
    POOL_SETTLEMENT_FAILED_RESPONSE,
    POOL_SYNC_NO_POOL_RESPONSE,
    POOL_SYNC_OK_RESPONSE,
    PoolHandler,
    PoolLoginResult,
)
from duco_server.gateway.protocol import (
    PoolLoginAddCommand,
    PoolLoginAddPayload,
    PoolLoginCommand,
    PoolLoginPayload,
    PoolLoginRemoveCommand,
    PoolLogoutCommand,
    PoolSyncBlocks,
    PoolSyncCommand,
    PoolSyncPayload,
)
from duco_server.infra.repos.pools import PoolRegistrationOutcome

POOL_SECRET = "pool-secret"


@dataclass
class FakePools:
    """Pools repository fake recording management calls."""

    login_result: bool = True
    sync_result: bool = True
    add_outcome: PoolRegistrationOutcome = PoolRegistrationOutcome.CREATED
    remove_result: bool = True
    logout_result: bool = True
    login_calls: list[dict[str, Any]] = field(default_factory=list)
    sync_calls: list[dict[str, Any]] = field(default_factory=list)
    add_calls: list[dict[str, Any]] = field(default_factory=list)
    remove_calls: list[str] = field(default_factory=list)
    logout_calls: list[str] = field(default_factory=list)

    async def logout_pool(self, identifier: str) -> bool:
        self.logout_calls.append(identifier)
        return self.logout_result

    async def login_pool(self, *, identifier: str, host: str, port: int) -> bool:
        self.login_calls.append({"identifier": identifier, "host": host, "port": port})
        return self.login_result

    async def record_sync(
        self,
        *,
        identifier: str,
        cpu: float,
        ram: float,
        connections: int,
        block_increase: int,
    ) -> bool:
        self.sync_calls.append(
            {
                "identifier": identifier,
                "cpu": cpu,
                "ram": ram,
                "connections": connections,
                "block_increase": block_increase,
            }
        )
        return self.sync_result

    async def add_pool(
        self,
        *,
        identifier: str,
        name: str,
        host: str,
        port: int,
        hidden: bool,
        secret_hash: str | None = None,
    ) -> PoolRegistrationOutcome:
        self.add_calls.append(
            {
                "identifier": identifier,
                "name": name,
                "host": host,
                "port": port,
                "hidden": hidden,
                "secret_hash": secret_hash,
            }
        )
        return self.add_outcome

    async def remove_pool(self, identifier: str) -> bool:
        self.remove_calls.append(identifier)
        return self.remove_result

    async def get_pool_name(self, identifier: str) -> str | None:
        return "Pool One" if identifier == "pool-1" else None


@dataclass
class FakeSettlement:
    """Pool settlement fake recording settle calls."""

    error: Exception | None = None
    settle_calls: list[str] = field(default_factory=list)

    async def settle(self, pool_id: str) -> object:
        self.settle_calls.append(pool_id)
        if self.error is not None:
            raise self.error
        return None


def _handler(
    *,
    pools: FakePools | None = None,
    pool_password: str | None = POOL_SECRET,
    hmac_secret: str | None = None,
    require_hmac_signature: bool = False,
    settlement: FakeSettlement | None = None,
) -> tuple[PoolHandler, FakePools]:
    repository = pools or FakePools()
    secret = SecretStr(pool_password) if pool_password is not None else None
    hmac = SecretStr(hmac_secret) if hmac_secret is not None else None
    handler = PoolHandler(
        pools=repository,  # type: ignore[arg-type]
        pool_password=secret,
        hmac_secret=hmac,
        require_hmac_signature=require_hmac_signature,
        settlement=settlement,  # type: ignore[arg-type]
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
            secret="pool-add-secret-0123456789abcdef",
        ),
    )


async def test_pool_login_updates_existing_pool() -> None:
    handler, pools = _handler()

    result = await handler.handle_login(_login_command(version=MIN_POOL_VERSION))

    assert result == PoolLoginResult(
        response=POOL_LOGIN_OK_RESPONSE,
        identifier="pool-1",
    )
    assert pools.login_calls == [{"identifier": "pool-1", "host": "127.0.0.1", "port": 2811}]


async def test_pool_login_rejects_old_pool_version_without_lookup() -> None:
    handler, pools = _handler()

    result = await handler.handle_login(_login_command(version=0.29))

    assert result == PoolLoginResult(response=POOL_LOGIN_FAILED_RESPONSE)
    assert pools.login_calls == []


async def test_pool_login_reports_unknown_identifier() -> None:
    pools = FakePools(login_result=False)
    handler, _ = _handler(pools=pools)

    result = await handler.handle_login(_login_command(identifier="missing"))

    assert result == PoolLoginResult(response=POOL_IDENTIFIER_NOT_FOUND_RESPONSE)


def _sync_command(*, block_increase: int = 3, post: bool = False) -> PoolSyncCommand:
    return PoolSyncCommand(
        payload=PoolSyncPayload(
            blocks=PoolSyncBlocks(blockIncrease=block_increase),
            cpu=12.5,
            ram=40.0,
            connections=7,
            post=post,
        )
    )


async def test_pool_sync_requires_bound_pool_identifier() -> None:
    handler, pools = _handler()

    response = await handler.handle_sync(_sync_command(), pool_identifier=None)

    assert response == POOL_SYNC_NO_POOL_RESPONSE
    assert pools.sync_calls == []


async def test_pool_sync_records_telemetry_and_blocks() -> None:
    handler, pools = _handler()

    response = await handler.handle_sync(
        _sync_command(block_increase=4),
        pool_identifier="pool-1",
    )

    assert response == POOL_SYNC_OK_RESPONSE
    assert pools.sync_calls == [
        {
            "identifier": "pool-1",
            "cpu": 12.5,
            "ram": 40.0,
            "connections": 7,
            "block_increase": 4,
        }
    ]


async def test_pool_sync_reports_removed_pool() -> None:
    pools = FakePools(sync_result=False)
    handler, _ = _handler(pools=pools)

    response = await handler.handle_sync(_sync_command(), pool_identifier="pool-1")

    assert response == POOL_IDENTIFIER_NOT_FOUND_RESPONSE


async def test_pool_sync_settles_rewards_only_when_post_is_true() -> None:
    settlement = FakeSettlement()
    handler, _ = _handler(settlement=settlement)

    response = await handler.handle_sync(
        _sync_command(post=True),
        pool_identifier="pool-1",
    )
    assert response == POOL_SYNC_OK_RESPONSE
    assert settlement.settle_calls == ["pool-1"]

    response = await handler.handle_sync(
        _sync_command(post=False),
        pool_identifier="pool-1",
    )
    assert response == POOL_SYNC_OK_RESPONSE
    assert settlement.settle_calls == ["pool-1"]


async def test_pool_sync_logs_settlement_failure_but_returns_sync_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[str] = []

    class FakeLogger:
        def exception(self, message: str, *args: object) -> None:
            errors.append(message % args)

    monkeypatch.setattr(pool_sync_module, "logger", FakeLogger())
    settlement = FakeSettlement(error=RuntimeError("endpoint down"))
    handler, _ = _handler(settlement=settlement)

    response = await handler.handle_sync(
        _sync_command(post=True),
        pool_identifier="pool-1",
    )

    assert response == POOL_SETTLEMENT_FAILED_RESPONSE
    assert settlement.settle_calls == ["pool-1"]
    assert errors == ["pool settlement failed for Pool One"]


def _sign_payload(model: Any, secret: str) -> dict[str, Any]:
    unsigned = model.model_dump(by_alias=True, exclude={"signature"}, mode="json")
    return {**unsigned, "signature": sign_pool_payload(unsigned, secret)}


async def test_pool_sync_and_login_verify_hmac_signature_when_configured() -> None:
    hmac_secret = "pool-hmac-secret"
    login_payload = PoolLoginPayload(
        host="127.0.0.1",
        port=2811,
        identifier="pool-1",
        name="Pool One",
        version=4.0,
    )
    signed_login = PoolLoginPayload(**_sign_payload(login_payload, hmac_secret))
    handler, pools = _handler(
        hmac_secret=hmac_secret,
        require_hmac_signature=True,
    )

    result = await handler.handle_login(PoolLoginCommand(payload=signed_login))
    assert result == PoolLoginResult(
        response=POOL_LOGIN_OK_RESPONSE,
        identifier="pool-1",
    )
    assert len(pools.login_calls) == 1

    unsigned = await handler.handle_login(_login_command())
    assert unsigned == PoolLoginResult(response=POOL_INVALID_SIGNATURE_RESPONSE)
    assert len(pools.login_calls) == 1

    sync_payload = PoolSyncPayload(
        blocks=PoolSyncBlocks(blockIncrease=4),
        cpu=12.5,
        ram=40.0,
        connections=7,
        post=True,
    )
    unsigned_sync = await handler.handle_sync(
        PoolSyncCommand(payload=sync_payload),
        pool_identifier="pool-1",
    )
    assert unsigned_sync == POOL_INVALID_SIGNATURE_RESPONSE
    assert pools.sync_calls == []

    signed_sync = PoolSyncPayload(**_sign_payload(sync_payload, hmac_secret))
    ok = await handler.handle_sync(
        PoolSyncCommand(payload=signed_sync),
        pool_identifier="pool-1",
    )
    assert ok == POOL_SYNC_OK_RESPONSE
    assert len(pools.sync_calls) == 1


async def test_pool_login_add_verifies_hmac_signature() -> None:
    hmac_secret = "pool-hmac-secret"
    command = _add_command()
    unsigned = PoolLoginAddPayload(
        host=command.payload.host,
        port=command.payload.port,
        identifier=command.payload.identifier,
        name=command.payload.name,
        hidden=command.payload.hidden,
        secret=command.payload.secret,
    )
    signed = PoolLoginAddPayload(**_sign_payload(unsigned, hmac_secret))
    handler, pools = _handler(
        hmac_secret=hmac_secret,
        require_hmac_signature=True,
    )

    rejected = await handler.handle_add(command)
    assert rejected == POOL_INVALID_SIGNATURE_RESPONSE
    assert pools.add_calls == []

    accepted = await handler.handle_add(PoolLoginAddCommand(password=POOL_SECRET, payload=signed))
    assert accepted == POOL_LOGIN_OK_RESPONSE
    assert len(pools.add_calls) == 1


async def test_pool_unsigned_payloads_allowed_when_hmac_not_required() -> None:
    handler, pools = _handler(hmac_secret="pool-hmac-secret")

    result = await handler.handle_login(_login_command())

    assert result == PoolLoginResult(
        response=POOL_LOGIN_OK_RESPONSE,
        identifier="pool-1",
    )
    assert len(pools.login_calls) == 1


async def test_pool_logout_marks_pool_offline() -> None:
    handler, pools = _handler()
    pools.logout_result = True

    response = await handler.handle_logout(
        PoolLogoutCommand(identifier="pool-1"),
        pool_identifier="pool-1",
    )

    assert response == POOL_LOGOUT_OK_RESPONSE
    assert pools.logout_calls == ["pool-1"]

    pools.logout_result = False
    response = await handler.handle_logout(
        PoolLogoutCommand(identifier="missing"),
        pool_identifier="missing",
    )
    assert response == POOL_IDENTIFIER_NOT_FOUND_RESPONSE

    unauthenticated = await handler.handle_logout(
        PoolLogoutCommand(identifier="pool-1"),
        pool_identifier=None,
    )
    assert unauthenticated != POOL_LOGOUT_OK_RESPONSE


async def test_pool_login_add_requires_pool_secret() -> None:
    handler, pools = _handler()
    command = PoolLoginAddCommand(
        password=POOL_SECRET,
        payload=PoolLoginAddPayload(
            host="pool.example",
            port=2811,
            identifier="pool-1",
            name="Pool One",
            hidden=True,
        ),
    )

    response = await handler.handle_add(command)

    assert response != POOL_LOGIN_OK_RESPONSE
    assert pools.add_calls == []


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
    assert len(pools.add_calls) == 1
    added = pools.add_calls[0]
    assert added["identifier"] == "pool-1"
    assert added["name"] == "Pool One"
    assert added["host"] == "pool.example"
    assert added["port"] == 2811
    assert added["hidden"] is True
    assert str(added["secret_hash"]).startswith("sha256$")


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


async def test_migrated_pool_login_requires_its_secret() -> None:
    from duco_server.domain.pools import hash_pool_secret
    from duco_server.infra.repos.pools import PoolAuthRecord

    secret = "migrated-pool-secret-0123456789abcd"

    class MigratedPools(FakePools):
        async def get_pool_auth(self, identifier: str) -> PoolAuthRecord | None:
            if identifier != "pool-1":
                return None
            return PoolAuthRecord(secret_hash=hash_pool_secret(secret))

    pools = MigratedPools()
    handler, _ = _handler(pools=pools)
    missing = _login_command()
    result = await handler.handle_login(missing)
    assert result.response == POOL_AUTH_FAILED_RESPONSE

    wrong = PoolLoginCommand(
        payload=PoolLoginPayload(
            host="127.0.0.1",
            port=2811,
            identifier="pool-1",
            name="Pool One",
            version=4.0,
            secret="wrong-secret-12345678901234567890",
        )
    )
    assert (await handler.handle_login(wrong)).response == POOL_AUTH_FAILED_RESPONSE

    correct_payload = PoolLoginPayload(
        host="127.0.0.1",
        port=2811,
        identifier="pool-1",
        name="Pool One",
        version=4.0,
        secret=secret,
    )
    unsigned_payload = PoolLoginPayload(**_sign_payload(correct_payload, secret))
    accepted = await handler.handle_login(PoolLoginCommand(payload=unsigned_payload))
    assert accepted == PoolLoginResult(response=POOL_LOGIN_OK_RESPONSE, identifier="pool-1")

    unsigned = PoolLoginCommand(payload=correct_payload)
    assert (await handler.handle_login(unsigned)).response == POOL_INVALID_SIGNATURE_RESPONSE


async def test_pool_management_is_rate_limited_per_ip() -> None:
    from duco_server.gateway.ratelimit import RateLimitResult

    class DeniedLimiter:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def check_ip(self, ip_addr: str, *, cost: int = 1) -> RateLimitResult:
            del cost
            self.calls.append(ip_addr)
            return RateLimitResult(False, 0, 30)

        async def check_user(self, username: str, *, cost: int = 1) -> RateLimitResult:
            del username, cost
            return RateLimitResult(True, 1, 0)

    limiter = DeniedLimiter()
    pools = FakePools()
    handler = PoolHandler(
        pools=pools,  # type: ignore[arg-type]
        pool_password=SecretStr(POOL_SECRET),
        rate_limiter=limiter,  # type: ignore[arg-type]
    )

    response = await handler.handle_add(
        _add_command(),
        ip_addr="203.0.113.9",
    )

    assert response == POOL_RATE_LIMITED_RESPONSE
    assert limiter.calls == ["203.0.113.9"]
    assert pools.add_calls == []
