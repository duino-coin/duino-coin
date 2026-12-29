"""Asynchronous alt-account and chain-account checks."""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Final

from duco_server.config import get_admin_settings
from duco_server.domain.accounts import validate_username
from duco_server.infra.db import Database
from duco_server.infra.repos.alts import AltsRepository

logger = logging.getLogger(__name__)

ALT_ACCOUNT_THRESHOLD: Final = 3
MAX_CHAIN_ADDRESS_LENGTH: Final = 256


class InvalidChainAddressError(ValueError):
    """Chain address is empty, too long or contains control characters."""


@dataclass(frozen=True, slots=True)
class AltCheckResult:
    """Result of checking one username against an IP's known accounts."""

    is_alt: bool
    usernames: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ChainAccountResult:
    """Result of checking/binding a chain address to a username."""

    is_mismatch: bool
    existing_username: str | None = None
    created: bool = False


class AltAccountChecker:
    """Validate and persist alt-account observations asynchronously."""

    def __init__(
        self,
        repository: AltsRepository,
        *,
        whitelisted_ips: frozenset[str] = frozenset(),
        whitelisted_usernames: frozenset[str] = frozenset(),
    ) -> None:
        self._repository = repository
        self._whitelisted_ips = whitelisted_ips
        self._whitelisted_usernames = whitelisted_usernames

    async def check_ip(self, ip: str, username: str) -> AltCheckResult:
        """Record username for an IP and flag when 3+ distinct users share it."""
        validated_username = validate_username(username)
        normalized_ip = _normalize_ip(ip)
        if (
            normalized_ip in self._whitelisted_ips
            or validated_username in self._whitelisted_usernames
        ):
            return AltCheckResult(is_alt=False)

        existing = list(await self._repository.list_usernames_for_ip(normalized_ip))
        if not existing:
            await self._repository.add_alt_username(normalized_ip, validated_username)
            return AltCheckResult(is_alt=False)
        if validated_username == existing[0]:
            return AltCheckResult(is_alt=False)
        if validated_username not in existing:
            await self._repository.add_alt_username(normalized_ip, validated_username)
            existing.append(validated_username)
        return AltCheckResult(
            is_alt=len(existing) >= ALT_ACCOUNT_THRESHOLD,
            usernames=tuple(existing),
        )

    async def check_chain_account(
        self,
        address: str,
        username: str,
    ) -> ChainAccountResult:
        """Bind a chain address on first use and flag username mismatches."""
        validated_address = validate_chain_address(address)
        validated_username = validate_username(username)
        if validated_username in self._whitelisted_usernames:
            return ChainAccountResult(is_mismatch=False)

        existing = await self._repository.get_chain_account(validated_address)
        if existing is None:
            created = await self._repository.add_chain_account(
                validated_address,
                validated_username,
            )
            if created:
                return ChainAccountResult(is_mismatch=False, created=True)
            existing = await self._repository.get_chain_account(validated_address)
        if existing == validated_username:
            return ChainAccountResult(is_mismatch=False)
        return ChainAccountResult(
            is_mismatch=True,
            existing_username=existing,
        )


def validate_chain_address(address: str) -> str:
    """Validate a chain address as a bounded single-line identifier."""
    if (
        not address
        or address.strip() != address
        or len(address) > MAX_CHAIN_ADDRESS_LENGTH
        or any(ord(char) < 32 or ord(char) == 127 for char in address)
    ):
        raise InvalidChainAddressError("invalid chain address")
    return address


def _normalize_ip(ip: str) -> str:
    return str(ip_address(ip.strip()))


def build_parser() -> argparse.ArgumentParser:
    """Build the alt-account check CLI parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.alts",
        description="Run asynchronous alt-account and chain-account checks.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ip_parser = subparsers.add_parser("check-ip", help="check usernames sharing an IP")
    ip_parser.add_argument("ip")
    ip_parser.add_argument("username")

    chain_parser = subparsers.add_parser(
        "check-chain",
        help="bind/check a chain address against a username",
    )
    chain_parser.add_argument("address")
    chain_parser.add_argument("username")
    return parser


async def execute_command(
    args: argparse.Namespace,
    *,
    checker: AltAccountChecker,
    output: Callable[[str], None] = print,
) -> int:
    """Execute one alt-account CLI command and return a process exit code."""
    try:
        if args.command == "check-ip":
            result = await checker.check_ip(args.ip, args.username)
            if result.is_alt:
                output("ALT\t" + " ".join(result.usernames or ()))
            elif result.usernames:
                output("OBSERVED\t" + " ".join(result.usernames))
            else:
                output("OK")
            return 0
        if args.command == "check-chain":
            chain_result = await checker.check_chain_account(
                args.address,
                args.username,
            )
            if chain_result.is_mismatch:
                output(f"MISMATCH\t{chain_result.existing_username or 'unknown'}")
            elif chain_result.created:
                output("LINKED")
            else:
                output("OK")
            return 0
    except ValueError as exc:
        output(f"Invalid request: {exc}")
        return 2
    output(f"Unsupported command: {args.command}")
    return 2


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        checker = AltAccountChecker(AltsRepository(database))
        return await execute_command(args, checker=checker)
    finally:
        await database.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, connect to PostgreSQL and run one alt-account check."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
