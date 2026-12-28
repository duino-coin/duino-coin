"""Administrative CLI for moderation and account operations."""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Sequence
from decimal import Decimal

from duco_server.config import get_admin_settings
from duco_server.domain.accounts import InvalidUsernameError, validate_username
from duco_server.infra.db import Database
from duco_server.infra.repos.pools import PoolsRepository, PoolSummary
from duco_server.infra.repos.users import UserRepository

DEFAULT_ACTOR = "admin"


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.admin",
        description="Administrative operations for the Duino-Coin master database.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    balance_parser = subparsers.add_parser("balance", help="show an account balance")
    balance_parser.add_argument("username")

    ban_parser = subparsers.add_parser("ban", help="ban an account")
    ban_parser.add_argument("username")
    ban_parser.add_argument("--reason", required=True)
    ban_parser.add_argument("--actor", default=DEFAULT_ACTOR)

    unban_parser = subparsers.add_parser("unban", help="unban an account")
    unban_parser.add_argument("username")
    unban_parser.add_argument("--actor", default=DEFAULT_ACTOR)

    subparsers.add_parser("pools", help="list registered pools")
    return parser


async def execute_command(
    args: argparse.Namespace,
    *,
    users: UserRepository,
    pools: PoolsRepository,
    output: Callable[[str], None] = print,
) -> int:
    """Execute one parsed admin command and return a process exit code."""
    if args.command == "pools":
        summaries = await pools.list_pools()
        if not summaries:
            output("No pools registered")
            return 0
        output("identifier\tname\thost\tport\tstatus\tconnections\thidden\tdisabled")
        for pool in summaries:
            output(_format_pool(pool))
        return 0

    try:
        username = validate_username(args.username)
    except InvalidUsernameError:
        output(f"Invalid username: {args.username}")
        return 2

    if args.command == "balance":
        balance = await users.get_balance(username)
        if balance is None:
            output(f"User not found: {username}")
            return 1
        output(_format_decimal(balance))
        return 0

    if args.command == "ban":
        try:
            updated = await users.set_ban(
                username,
                banned=True,
                reason=args.reason,
                actor=args.actor,
            )
        except ValueError as exc:
            output(f"Invalid request: {exc}")
            return 2
        if not updated:
            output(f"User not found: {username}")
            return 1
        output(f"Banned {username}")
        return 0

    if args.command == "unban":
        try:
            updated = await users.set_ban(
                username,
                banned=False,
                reason="None",
                actor=args.actor,
            )
        except ValueError as exc:
            output(f"Invalid request: {exc}")
            return 2
        if not updated:
            output(f"User not found: {username}")
            return 1
        output(f"Unbanned {username}")
        return 0

    output(f"Unsupported command: {args.command}")
    return 2


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _format_pool(pool: PoolSummary) -> str:
    host = pool.host or pool.ip or "unknown"
    port = "" if pool.port is None else str(pool.port)
    return (
        f"{pool.identifier}\t{pool.name}\t{host}\t{port}\t{pool.status}\t"
        f"{pool.connections}\t{pool.hidden}\t{pool.disabled}"
    )


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        return await execute_command(
            args,
            users=UserRepository(database),
            pools=PoolsRepository(database),
        )
    finally:
        await database.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, connect to PostgreSQL and run an admin command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
