"""Tests for the csf-compatible firewall backend."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from duco_server.config import FirewallSettings
from duco_server.infra.firewall import (
    Firewall,
    FirewallBan,
    FirewallCommandResult,
    FirewallError,
    InvalidIPAddressError,
    SubprocessFirewallRunner,
)


@dataclass
class FakeRunner:
    """Firewall runner fake recording argv tuples."""

    result: FirewallCommandResult = field(
        default_factory=lambda: FirewallCommandResult(returncode=0, stdout="", stderr="")
    )
    error: Exception | None = None
    commands: list[tuple[str, ...]] = field(default_factory=list)

    def run(self, command: Sequence[str]) -> FirewallCommandResult:
        self.commands.append(tuple(command))
        if self.error is not None:
            raise self.error
        return self.result


def test_temporary_and_perm_ban_use_csf_argv_without_shell() -> None:
    runner = FakeRunner()
    firewall = Firewall(runner=runner)

    assert firewall.temporary_ban("192.0.2.10") is True
    assert firewall.perm_ban("2001:db8::1") is True

    assert runner.commands == [
        ("csf", "-td", "192.0.2.10"),
        ("csf", "-d", "2001:db8::1"),
    ]


def test_custom_binary_and_trimmed_ip() -> None:
    runner = FakeRunner()
    firewall = Firewall(binary="/usr/sbin/csf", runner=runner)

    assert firewall.temporary_ban(" 192.0.2.10 ") is True
    assert runner.commands == [("/usr/sbin/csf", "-td", "192.0.2.10")]


@pytest.mark.parametrize("ip", ["", "not-an-ip", "192.0.2.1; rm -rf /", "999.1.1.1"])
def test_invalid_ip_is_rejected_before_running_command(ip: str) -> None:
    runner = FakeRunner()
    firewall = Firewall(runner=runner)

    with pytest.raises(InvalidIPAddressError, match="invalid IP"):
        firewall.temporary_ban(ip)

    assert runner.commands == []


def test_whitelisted_ip_is_skipped(tmp_path: Path) -> None:
    whitelist = tmp_path / "whitelisted.txt"
    whitelist.write_text("# comment\n192.0.2.10\nnot-an-ip\n2001:db8::1\n", encoding="utf-8")
    runner = FakeRunner()
    firewall = Firewall(whitelist_path=whitelist, runner=runner)

    assert firewall.temporary_ban("192.0.2.10") is False
    assert firewall.perm_ban("2001:db8::1") is False
    assert runner.commands == []


def test_missing_whitelist_file_is_treated_as_empty(tmp_path: Path) -> None:
    runner = FakeRunner()
    firewall = Firewall(whitelist_path=tmp_path / "missing.txt", runner=runner)

    assert firewall.perm_ban("192.0.2.10") is True
    assert runner.commands == [("csf", "-d", "192.0.2.10")]


def test_nonzero_exit_raises_firewall_error() -> None:
    runner = FakeRunner(
        result=FirewallCommandResult(returncode=1, stdout="", stderr="permission denied")
    )
    firewall = Firewall(runner=runner)

    with pytest.raises(FirewallError, match="permission denied"):
        firewall.temporary_ban("192.0.2.10")


def test_firewall_validates_binary_and_whitelist_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="binary"):
        Firewall(binary="")

    whitelist_dir = tmp_path / "whitelist-dir"
    whitelist_dir.mkdir()
    firewall = Firewall(whitelist_path=whitelist_dir, runner=FakeRunner())
    with pytest.raises(FirewallError, match="whitelist"):
        firewall.temporary_ban("192.0.2.10")


def test_firewall_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREWALL_BINARY", "/usr/sbin/csf")
    monkeypatch.setenv("FIREWALL_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("FIREWALL_WHITELIST_PATH", "config/whitelisted.txt")
    settings = FirewallSettings(_env_file=None)
    firewall = Firewall.from_settings(settings)

    assert firewall is not None

    monkeypatch.setenv("FIREWALL_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError, match="FIREWALL_TIMEOUT_SECONDS"):
        FirewallSettings(_env_file=None)


def test_subprocess_runner_captures_output_and_errors() -> None:
    runner = SubprocessFirewallRunner(timeout_seconds=5)

    success = runner.run([sys.executable, "-c", "print('ok')"])
    failure = runner.run([sys.executable, "-c", "raise SystemExit(2)"])

    assert success.returncode == 0
    assert success.stdout.strip() == "ok"
    assert failure.returncode == 2

    missing = SubprocessFirewallRunner(timeout_seconds=5)
    with pytest.raises(FirewallError, match="failed to execute"):
        missing.run(["definitely-missing-firewall-binary"])


def test_unban_removes_permanent_and_temporary_rules_with_argv() -> None:
    runner = FakeRunner()
    firewall = Firewall(runner=runner)

    assert firewall.unban(" 192.0.2.10 ") is True
    assert runner.commands == [
        ("csf", "--denyrm", "192.0.2.10"),
        ("csf", "--temprm", "192.0.2.10"),
    ]

    assert firewall.unban("2001:db8::1") is True
    assert runner.commands[-2:] == [
        ("csf", "--denyrm", "2001:db8::1"),
        ("csf", "--temprm", "2001:db8::1"),
    ]
    with pytest.raises(InvalidIPAddressError):
        firewall.unban("not-an-ip")


def test_unban_accepts_partial_success_and_reports_total_failure() -> None:
    partial = FakeRunner()
    original_run = partial.run

    def run_partial(command: Sequence[str]) -> FirewallCommandResult:
        if "--temprm" in command:
            partial.commands.append(tuple(command))
            return FirewallCommandResult(1, "", "no temp entry")
        return original_run(command)

    partial.run = run_partial  # type: ignore[method-assign]
    firewall = Firewall(runner=partial)
    assert firewall.unban("192.0.2.10") is True

    failing = FakeRunner(result=FirewallCommandResult(returncode=1, stdout="", stderr="denied"))
    with pytest.raises(FirewallError, match="denied"):
        Firewall(runner=failing).unban("192.0.2.10")


def test_list_bans_reads_csf_deny_and_tempban(tmp_path: Path) -> None:
    deny = tmp_path / "csf.deny"
    deny.write_text(
        "# comment\n"
        "Include /etc/csf/csf.deny.extra\n"
        "192.0.2.10 # abuse\n"
        "not-an-ip ignored\n"
        "203.0.113.0/24 spam\n",
        encoding="utf-8",
    )
    tempban = tmp_path / "csf.tempban"
    tempban.write_text(
        "1767224400|198.51.100.7||inout|1209600|lfd brute force\n"
        "1767224400:198.51.100.8:legacy temp\n"
        "bad-line\n",
        encoding="utf-8",
    )
    firewall = Firewall(deny_path=deny, tempban_path=tempban, runner=FakeRunner())

    bans = firewall.list_bans()

    assert bans == (
        FirewallBan("192.0.2.10", "permanent", "abuse"),
        FirewallBan("203.0.113.0/24", "permanent", "spam"),
        FirewallBan(
            "198.51.100.7",
            "temporary",
            "lfd brute force",
            datetime.fromtimestamp(1767224400, tz=UTC),
        ),
        FirewallBan(
            "198.51.100.8",
            "temporary",
            "legacy temp",
            datetime.fromtimestamp(1767224400, tz=UTC),
        ),
    )


def test_list_bans_handles_missing_files_and_errors(tmp_path: Path) -> None:
    firewall = Firewall(
        deny_path=tmp_path / "missing.deny",
        tempban_path=tmp_path / "missing.tempban",
        runner=FakeRunner(),
    )
    assert firewall.list_bans() == ()

    unreadable = tmp_path / "dir"
    unreadable.mkdir()
    with pytest.raises(FirewallError, match="deny file"):
        Firewall(deny_path=unreadable, runner=FakeRunner()).list_bans()
    with pytest.raises(FirewallError, match="tempban file"):
        Firewall(
            deny_path=tmp_path / "missing.deny",
            tempban_path=unreadable,
            runner=FakeRunner(),
        ).list_bans()
