"""Tests for the asynchronous alt-account checker and CLI."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from duco_server.workers.alts import (
    AltAccountChecker,
    build_parser,
    execute_command,
    validate_chain_address,
)


@dataclass
class FakeAltsRepository:
    """Alt-account repository fake backed by in-memory state."""

    usernames: list[str] = field(default_factory=list)
    chain_accounts: dict[str, str] = field(default_factory=dict)
    list_calls: list[str] = field(default_factory=list)
    add_ip_calls: list[tuple[str, str]] = field(default_factory=list)
    add_chain_calls: list[tuple[str, str]] = field(default_factory=list)
    get_chain_calls: list[str] = field(default_factory=list)

    async def list_usernames_for_ip(self, ip: object) -> tuple[str, ...]:
        self.list_calls.append(str(ip))
        return tuple(self.usernames)

    async def add_alt_username(self, ip: object, username: str) -> bool:
        self.add_ip_calls.append((str(ip), username))
        if username in self.usernames:
            return False
        self.usernames.append(username)
        return True

    async def get_chain_account(self, address: str) -> str | None:
        self.get_chain_calls.append(address)
        return self.chain_accounts.get(address)

    async def add_chain_account(self, address: str, username: str) -> bool:
        self.add_chain_calls.append((address, username))
        if address in self.chain_accounts:
            return False
        self.chain_accounts[address] = username
        return True


def _checker(repository: FakeAltsRepository, **kwargs: object) -> AltAccountChecker:
    return AltAccountChecker(repository, **kwargs)  # type: ignore[arg-type]


async def test_first_username_for_ip_is_recorded_without_alt_flag() -> None:
    repository = FakeAltsRepository()
    checker = _checker(repository)

    result = await checker.check_ip("192.0.2.10", "alice")

    assert result.is_alt is False
    assert result.usernames is None
    assert repository.add_ip_calls == [("192.0.2.10", "alice")]


async def test_second_username_is_observed_and_third_flags_alt() -> None:
    repository = FakeAltsRepository(usernames=["alice"])
    checker = _checker(repository)

    second = await checker.check_ip("192.0.2.10", "bob")
    assert second.is_alt is False
    assert second.usernames == ("alice", "bob")
    assert repository.add_ip_calls == [("192.0.2.10", "bob")]

    third = await checker.check_ip("192.0.2.10", "carol")
    assert third.is_alt is True
    assert third.usernames == ("alice", "bob", "carol")
    assert repository.add_ip_calls[-1] == ("192.0.2.10", "carol")


async def test_primary_username_is_not_updated_or_flagged() -> None:
    repository = FakeAltsRepository(usernames=["alice", "bob", "carol"])
    checker = _checker(repository)

    result = await checker.check_ip("192.0.2.10", "alice")

    assert result.is_alt is False
    assert result.usernames is None
    assert repository.add_ip_calls == []


async def test_existing_secondary_username_is_flagged_without_duplicate_insert() -> None:
    repository = FakeAltsRepository(usernames=["alice", "bob", "carol"])
    checker = _checker(repository)

    result = await checker.check_ip("192.0.2.10", "bob")

    assert result.is_alt is True
    assert result.usernames == ("alice", "bob", "carol")
    assert repository.add_ip_calls == []


async def test_whitelisted_ip_or_username_skips_repository() -> None:
    repository = FakeAltsRepository(usernames=["alice"])
    checker = AltAccountChecker(
        repository,  # type: ignore[arg-type]
        whitelisted_ips=frozenset({"192.0.2.10"}),
        whitelisted_usernames=frozenset({"carol"}),
    )

    assert (await checker.check_ip("192.0.2.10", "bob")).is_alt is False
    assert (await checker.check_ip("192.0.2.11", "carol")).is_alt is False
    assert repository.list_calls == []


async def test_check_ip_normalizes_ipv6_and_validates_inputs() -> None:
    repository = FakeAltsRepository()
    checker = _checker(repository)

    await checker.check_ip("2001:0db8::1", "alice")
    assert repository.list_calls == ["2001:db8::1"]
    assert repository.add_ip_calls == [("2001:db8::1", "alice")]

    with pytest.raises(ValueError, match="address"):
        await checker.check_ip("not-an-ip", "alice")
    with pytest.raises(ValueError, match="invalid username"):
        await checker.check_ip("192.0.2.10", "bad name")


async def test_chain_account_binds_once_and_flags_mismatch() -> None:
    repository = FakeAltsRepository()
    checker = _checker(repository)

    created = await checker.check_chain_account("addr-1", "alice")
    assert created.is_mismatch is False
    assert created.created is True
    assert repository.chain_accounts == {"addr-1": "alice"}

    same = await checker.check_chain_account("addr-1", "alice")
    assert same.is_mismatch is False
    assert same.created is False

    mismatch = await checker.check_chain_account("addr-1", "bob")
    assert mismatch.is_mismatch is True
    assert mismatch.existing_username == "alice"
    assert repository.chain_accounts == {"addr-1": "alice"}


async def test_chain_account_whitelist_and_validation() -> None:
    repository = FakeAltsRepository()
    checker = AltAccountChecker(
        repository,  # type: ignore[arg-type]
        whitelisted_usernames=frozenset({"alice"}),
    )

    assert (await checker.check_chain_account("addr-1", "alice")).created is False
    assert repository.get_chain_calls == []
    with pytest.raises(ValueError, match="invalid chain address"):
        await checker.check_chain_account("", "alice")
    with pytest.raises(ValueError, match="invalid chain address"):
        await checker.check_chain_account("bad\naddress", "alice")
    with pytest.raises(ValueError, match="invalid chain address"):
        validate_chain_address("x" * 257)


async def test_cli_reports_alt_observed_and_chain_states() -> None:
    parser = build_parser()
    repository = FakeAltsRepository(usernames=["alice"])
    checker = _checker(repository)

    output: list[str] = []
    second = await execute_command(
        parser.parse_args(["check-ip", "192.0.2.10", "bob"]),
        checker=checker,
        output=output.append,
    )
    assert second == 0
    assert output == ["OBSERVED\talice bob"]

    output.clear()
    third = await execute_command(
        parser.parse_args(["check-ip", "192.0.2.10", "carol"]),
        checker=checker,
        output=output.append,
    )
    assert third == 0
    assert output == ["ALT\talice bob carol"]

    output.clear()
    linked = await execute_command(
        parser.parse_args(["check-chain", "addr-1", "alice"]),
        checker=checker,
        output=output.append,
    )
    assert linked == 0
    assert output == ["LINKED"]

    output.clear()
    okay = await execute_command(
        parser.parse_args(["check-chain", "addr-1", "alice"]),
        checker=checker,
        output=output.append,
    )
    assert okay == 0
    assert output == ["OK"]

    output.clear()
    mismatch = await execute_command(
        parser.parse_args(["check-chain", "addr-1", "bob"]),
        checker=checker,
        output=output.append,
    )
    assert mismatch == 0
    assert output == ["MISMATCH\talice"]

    output.clear()
    invalid = await execute_command(
        parser.parse_args(["check-ip", "not-an-ip", "alice"]),
        checker=checker,
        output=output.append,
    )
    assert invalid == 2
    assert output[0].startswith("Invalid request:")
