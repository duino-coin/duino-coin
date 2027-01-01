"""Administrative CLI for moderation and account operations."""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Sequence
from decimal import Decimal

from duco_server.config import get_admin_settings
from duco_server.domain.accounts import InvalidUsernameError, validate_username
from duco_server.domain.pools import (
    InvalidPoolIdentifierError,
    generate_pool_secret,
    hash_pool_secret,
    validate_pool_identifier,
)
from duco_server.gateway.sessions import SessionStore
from duco_server.infra.db import Database
from duco_server.infra.moderation_lists import ModerationFiles
from duco_server.infra.redis import create_redis_client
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

    for command_name in ("verify", "unverify"):
        verification_parser = subparsers.add_parser(
            command_name,
            help=f"{command_name} a user's rig",
        )
        verification_parser.add_argument("username")
        verification_parser.add_argument("--actor", default=DEFAULT_ACTOR)

    for command_name in ("jail", "unjail", "whitelist-user", "unwhitelist-user"):
        list_parser = subparsers.add_parser(command_name)
        list_parser.add_argument("username")
    for command_name in ("whitelist-ip", "unwhitelist-ip"):
        ip_parser = subparsers.add_parser(command_name)
        ip_parser.add_argument("ip")

    pools_parser = subparsers.add_parser("pools", help="list registered pools")
    pools_parser.add_argument(
        "--show-legacy-identifiers",
        action="store_true",
        help="also print identifiers of pools that still use legacy identifier auth",
    )

    pool_secret_parser = subparsers.add_parser(
        "pool-secret",
        help="generate and install a per-pool secret (prints it once)",
    )
    pool_secret_parser.add_argument("identifier")
    return parser


async def execute_command(
    args: argparse.Namespace,
    *,
    users: UserRepository,
    pools: PoolsRepository,
    moderation: ModerationFiles | None = None,
    sessions: SessionStore | None = None,
    output: Callable[[str], None] = print,
) -> int:
    """Execute one parsed admin command and return a process exit code."""
    moderation_files = moderation or ModerationFiles()
    if args.command in {
        "jail",
        "unjail",
        "whitelist-user",
        "unwhitelist-user",
        "whitelist-ip",
        "unwhitelist-ip",
    }:
        try:
            if args.command in {"whitelist-ip", "unwhitelist-ip"}:
                changed = (
                    moderation_files.add_whitelisted_ip(args.ip)
                    if args.command == "whitelist-ip"
                    else moderation_files.remove_whitelisted_ip(args.ip)
                )
                target = args.ip
            elif args.command in {"jail", "unjail"}:
                changed = (
                    moderation_files.add_jailed(args.username)
                    if args.command == "jail"
                    else moderation_files.remove_jailed(args.username)
                )
                target = args.username
            elif args.command == "whitelist-user":
                changed = moderation_files.add_whitelisted_username(args.username)
                target = args.username
            else:
                changed = moderation_files.remove_whitelisted_username(args.username)
                target = args.username
        except ValueError as exc:
            output(f"Invalid request: {exc}")
            return 2
        state = (
            "added"
            if args.command.startswith(("jail", "whitelist")) and changed
            else ("removed" if changed else "unchanged")
        )
        output(f"{args.command} {target}: {state}")
        return 0
    if args.command == "pool-secret":
        try:
            identifier = validate_pool_identifier(args.identifier)
        except InvalidPoolIdentifierError:
            output("Invalid pool identifier")
            return 2
        secret = generate_pool_secret()
        updated = await pools.set_pool_secret_hash(identifier, hash_pool_secret(secret))
        if not updated:
            output(f"Pool not found or disabled: {identifier}")
            return 1
        output(f"Pool {identifier} secret (shown once): {secret}")
        return 0
    if args.command == "pools":
        summaries = await pools.list_pools()
        if not summaries:
            output("No pools registered")
            return 0
        output("identifier\tname\thost\tport\tstatus\tconnections\thidden\tdisabled")
        show_legacy = bool(getattr(args, "show_legacy_identifiers", False))
        for pool in summaries:
            output(_format_pool(pool, show_legacy=show_legacy))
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
        if sessions is not None:
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    await sessions.revoke_user_sessions(username)
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    if attempt < 2:
                        await asyncio.sleep(0.05)
            if last_error is not None:
                output(
                    f"Failed to revoke active sessions for {username}; user was not banned: "
                    f"{last_error}"
                )
                return 1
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

    if args.command in {"verify", "unverify"}:
        verified = args.command == "verify"
        updated = await users.set_rig_verified(
            username,
            verified=verified,
            actor=args.actor,
        )
        if not updated:
            output(f"User not found: {username}")
            return 1
        output(f"{'Verified' if verified else 'Unverified'} {username}")
        return 0

    output(f"Unsupported command: {args.command}")
    return 2


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _format_pool(pool: PoolSummary, *, show_legacy: bool = False) -> str:
    host = pool.host or pool.ip or "unknown"
    port = "" if pool.port is None else str(pool.port)
    identifier = pool.identifier
    if not pool.secret_configured and not show_legacy:
        identifier = f"{identifier[:2]}***"
    return (
        f"{identifier}\t{pool.name}\t{host}\t{port}\t{pool.status}\t"
        f"{pool.connections}\t{pool.hidden}\t{pool.disabled}"
    )


async def _run_cli(args: argparse.Namespace) -> int:
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    redis = create_redis_client(settings.redis_url)
    try:
        return await execute_command(
            args,
            users=UserRepository(database),
            pools=PoolsRepository(database),
            sessions=SessionStore(redis),
        )
    finally:
        await redis.aclose()
        await database.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, connect to PostgreSQL and run an admin command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
