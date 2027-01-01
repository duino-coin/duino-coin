"""Tests for the administrative CLI commands."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from duco_server.infra.repos.pools import PoolSummary
from duco_server.workers import admin as admin_module
from duco_server.workers.admin import build_parser, execute_command


@dataclass
class FakeUsers:
    """User repository fake recording moderation calls."""

    balances: dict[str, Decimal] = field(default_factory=dict)
    set_ban_result: bool = True
    set_ban_error: ValueError | None = None
    ban_calls: list[dict[str, Any]] = field(default_factory=list)

    async def get_balance(self, username: str) -> Decimal | None:
        return self.balances.get(username)

    async def set_ban(
        self,
        username: str,
        *,
        banned: bool,
        reason: str,
        actor: str,
    ) -> bool:
        self.ban_calls.append(
            {
                "username": username,
                "banned": banned,
                "reason": reason,
                "actor": actor,
            }
        )
        if self.set_ban_error is not None:
            raise self.set_ban_error
        return self.set_ban_result


@dataclass
class FakePools:
    """Pools repository fake returning configured summaries."""

    summaries: tuple[PoolSummary, ...] = ()
    list_calls: int = 0
    secret_updates: list[tuple[str, str]] = field(default_factory=list)
    secret_update_result: bool = True

    async def list_pools(self) -> tuple[PoolSummary, ...]:
        self.list_calls += 1
        return self.summaries

    async def set_pool_secret_hash(self, identifier: str, secret_hash: str) -> bool:
        self.secret_updates.append((identifier, secret_hash))
        return self.secret_update_result


async def _execute(
    argv: list[str],
    *,
    users: FakeUsers | None = None,
    pools: FakePools | None = None,
) -> tuple[int, list[str], FakeUsers, FakePools]:
    args = build_parser().parse_args(argv)
    output: list[str] = []
    user_repo = users or FakeUsers()
    pool_repo = pools or FakePools()
    exit_code = await execute_command(
        args,
        users=user_repo,  # type: ignore[arg-type]
        pools=pool_repo,  # type: ignore[arg-type]
        output=output.append,
    )
    return exit_code, output, user_repo, pool_repo


async def test_balance_prints_formatted_balance() -> None:
    users = FakeUsers(balances={"alice": Decimal("12.5000000000")})

    exit_code, output, _, _ = await _execute(["balance", "alice"], users=users)

    assert exit_code == 0
    assert output == ["12.5"]


async def test_balance_reports_missing_and_invalid_users() -> None:
    exit_code, output, _, _ = await _execute(["balance", "missing"])
    assert exit_code == 1
    assert output == ["User not found: missing"]

    exit_code, output, _, _ = await _execute(["balance", "bad name"])
    assert exit_code == 2
    assert output == ["Invalid username: bad name"]


async def test_ban_records_actor_reason_and_reports_missing() -> None:
    exit_code, output, users, _ = await _execute(
        ["ban", "alice", "--reason", "multi-account", "--actor", "mod"]
    )
    assert exit_code == 0
    assert output == ["Banned alice"]
    assert users.ban_calls == [
        {
            "username": "alice",
            "banned": True,
            "reason": "multi-account",
            "actor": "mod",
        }
    ]

    exit_code, output, _, _ = await _execute(
        ["ban", "missing", "--reason", "abuse"],
        users=FakeUsers(set_ban_result=False),
    )
    assert exit_code == 1
    assert output == ["User not found: missing"]


async def test_ban_reports_validation_error() -> None:
    users = FakeUsers(set_ban_error=ValueError("ban reason must not be empty"))

    exit_code, output, _, _ = await _execute(
        ["ban", "alice", "--reason", " "],
        users=users,
    )

    assert exit_code == 2
    assert output == ["Invalid request: ban reason must not be empty"]


async def test_unban_clears_ban_with_default_actor() -> None:
    exit_code, output, users, _ = await _execute(["unban", "alice"])

    assert exit_code == 0
    assert output == ["Unbanned alice"]
    assert users.ban_calls == [
        {
            "username": "alice",
            "banned": False,
            "reason": "None",
            "actor": "admin",
        }
    ]


async def test_unban_reports_missing_user() -> None:
    exit_code, output, _, _ = await _execute(
        ["unban", "missing"],
        users=FakeUsers(set_ban_result=False),
    )

    assert exit_code == 1
    assert output == ["User not found: missing"]


async def test_pools_outputs_empty_and_registered_tables() -> None:
    exit_code, output, _, pools = await _execute(
        ["pools"],
        pools=FakePools(),
    )
    assert exit_code == 0
    assert output == ["No pools registered"]
    assert pools.list_calls == 1

    synced_at = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)
    pools = FakePools(
        summaries=(
            PoolSummary(
                identifier="pool-1",
                name="Pool One",
                host="pool.example",
                ip=None,
                port=2811,
                status="True",
                hidden=False,
                cpu=12.5,
                ram=40.0,
                connections=7,
                lastsync=synced_at,
                disabled=False,
                secret_configured=True,
            ),
            PoolSummary(
                identifier="pool-2",
                name="Pool Two",
                host=None,
                ip="127.0.0.1",
                port=None,
                status="False",
                hidden=True,
                cpu=None,
                ram=None,
                connections=0,
                lastsync=None,
                disabled=True,
                secret_configured=True,
            ),
        )
    )

    exit_code, output, _, _ = await _execute(["pools"], pools=pools)

    assert exit_code == 0
    assert output == [
        "identifier\tname\thost\tport\tstatus\tconnections\thidden\tdisabled",
        "pool-1\tPool One\tpool.example\t2811\tTrue\t7\tFalse\tFalse",
        "pool-2\tPool Two\t127.0.0.1\t\tFalse\t0\tTrue\tTrue",
    ]


async def test_pool_secret_prints_generated_secret_once_and_stores_hash() -> None:
    pools = FakePools()
    exit_code, output, _, _ = await _execute(["pool-secret", "pool-1"], pools=pools)

    assert exit_code == 0
    assert len(output) == 1
    assert "shown once" in output[0]
    assert len(pools.secret_updates) == 1
    identifier, stored_hash = pools.secret_updates[0]
    assert identifier == "pool-1"
    assert stored_hash.startswith("sha256$")
    printed_secret = output[0].rsplit(" ", 1)[-1]
    from duco_server.domain.pools import verify_pool_secret

    assert verify_pool_secret(printed_secret, stored_hash) is True


async def test_unsupported_command_returns_usage_error() -> None:
    args = build_parser().parse_args(["balance", "alice"])
    args.command = "unknown"
    output: list[str] = []

    exit_code = await execute_command(
        args,
        users=FakeUsers(),  # type: ignore[arg-type]
        pools=FakePools(),  # type: ignore[arg-type]
        output=output.append,
    )

    assert exit_code == 2
    assert output == ["Unsupported command: unknown"]


def test_main_parses_arguments_and_runs_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[object] = []

    def fake_asyncio_run(coroutine: Any) -> None:
        ran.append(coroutine)
        coroutine.close()

    monkeypatch.setattr(admin_module.asyncio, "run", fake_asyncio_run)
    admin_module.main(["pools"])
    assert len(ran) == 1
