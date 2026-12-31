"""Tests for legacy moderation admin commands and file lists."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from duco_server.infra.moderation_lists import ModerationFiles
from duco_server.workers.admin import build_parser, execute_command


@dataclass
class FakeUsers:
    verified_calls: list[tuple[str, bool, str]] = field(default_factory=list)
    result: bool = True

    async def set_rig_verified(
        self,
        username: str,
        *,
        verified: bool,
        actor: str,
    ) -> bool:
        self.verified_calls.append((username, verified, actor))
        return self.result


@dataclass
class FakePools:
    async def list_pools(self) -> tuple[object, ...]:
        return ()


async def _execute(
    argv: list[str],
    *,
    users: FakeUsers | None = None,
    moderation: ModerationFiles | None = None,
) -> tuple[int, list[str], FakeUsers]:
    args = build_parser().parse_args(argv)
    output: list[str] = []
    user_repo = users or FakeUsers()
    code = await execute_command(
        args,
        users=user_repo,  # type: ignore[arg-type]
        pools=FakePools(),  # type: ignore[arg-type]
        moderation=moderation,
        output=output.append,
    )
    return code, output, user_repo


async def test_admin_verify_and_unverify_delegate_to_repository() -> None:
    users = FakeUsers()
    code, output, _ = await _execute(
        ["verify", "alice", "--actor", "mod"],
        users=users,
    )
    assert code == 0
    assert output == ["Verified alice"]
    code, output, _ = await _execute(["unverify", "alice"], users=users)
    assert code == 0
    assert output == ["Unverified alice"]
    assert users.verified_calls == [
        ("alice", True, "mod"),
        ("alice", False, "admin"),
    ]

    code, output, _ = await _execute(
        ["verify", "alice"],
        users=FakeUsers(result=False),
    )
    assert code == 1
    assert output == ["User not found: alice"]


async def test_admin_jail_and_whitelist_file_commands(tmp_path: Path) -> None:
    moderation = ModerationFiles(
        jailed_file=tmp_path / "jailed.txt",
        whitelist_ips_file=tmp_path / "whitelisted.txt",
        whitelist_usernames_file=tmp_path / "whitelistedUsernames.txt",
    )

    code, output, _ = await _execute(["jail", "alice"], moderation=moderation)
    assert (code, output) == (0, ["jail alice: added"])
    assert moderation.list_jailed() == ("alice",)
    assert (tmp_path / "jailed.txt").read_text(encoding="utf-8") == "alice\n"

    code, output, _ = await _execute(["jail", "alice"], moderation=moderation)
    assert (code, output) == (0, ["jail alice: unchanged"])
    code, output, _ = await _execute(["unjail", "alice"], moderation=moderation)
    assert (code, output) == (0, ["unjail alice: removed"])
    code, output, _ = await _execute(["unjail", "alice"], moderation=moderation)
    assert (code, output) == (0, ["unjail alice: unchanged"])

    code, output, _ = await _execute(
        ["whitelist-ip", "127.0.0.1"],
        moderation=moderation,
    )
    assert (code, output) == (0, ["whitelist-ip 127.0.0.1: added"])
    assert moderation.list_whitelisted_ips() == ("127.0.0.1",)
    code, output, _ = await _execute(
        ["unwhitelist-ip", "127.0.0.1"],
        moderation=moderation,
    )
    assert (code, output) == (0, ["unwhitelist-ip 127.0.0.1: removed"])

    code, output, _ = await _execute(
        ["whitelist-user", "bob"],
        moderation=moderation,
    )
    assert (code, output) == (0, ["whitelist-user bob: added"])
    assert moderation.list_whitelisted_usernames() == ("bob",)

    code, output, _ = await _execute(["jail", "bad name"], moderation=moderation)
    assert code == 2
    assert output[0].startswith("Invalid request:")
    code, output, _ = await _execute(
        ["whitelist-ip", "not-an-ip"],
        moderation=moderation,
    )
    assert code == 2
    assert output[0].startswith("Invalid request:")
