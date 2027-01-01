"""Facade re-exporting the symbols the REST API imports from Server.py.

No heavy side effects on import: no database, Redis, network or subprocess
connections are opened. Legacy functions perform no shell commands; moderation
and mail hooks log and report that their external backends are not configured
unless a real backend is available.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from duco_server.infra.db import Database
    from duco_server.infra.firewall import Firewall

logger = logging.getLogger(__name__)

_firewall_backend: Firewall | None = None
_mail_backend: Callable[[str, float], None] | None = None

DB_TIMEOUT: Final = 3
SERVER_VER: Final = 4.0
SAVE_TIME: Final = 15
BCRYPT_ROUNDS: Final = 10
DECIMALS: Final = 20
SOCKET_TIMEOUT: Final = 5

CONFIG_BASE_DIR: Final = "config"
DATABASE: Final = f"{CONFIG_BASE_DIR}/crypto_database.db"
BLOCKCHAIN: Final = f"{CONFIG_BASE_DIR}/duino_blockchain.db"
POOL_DATABASE: Final = f"{CONFIG_BASE_DIR}/pools_database.db"
CONFIG_POOLS: Final = f"{CONFIG_BASE_DIR}/pools_database.db"
CONFIG_TRANSACTIONS: Final = f"{CONFIG_BASE_DIR}/transactions.db"
CONFIG_BLOCKS: Final = f"{CONFIG_BASE_DIR}/foundBlocks.db"
CONFIG_MINERAPI: Final = f"{CONFIG_BASE_DIR}/minerapi.db"
CONFIG_ALTS: Final = f"{CONFIG_BASE_DIR}/alt_accounts.db"
CONFIG_GIFT_CARDS: Final = f"{CONFIG_BASE_DIR}/gift_cards.db"
CONFIG_LIMITS: Final = f"{CONFIG_BASE_DIR}/limits.db"
CONFIG_BANS: Final = f"{CONFIG_BASE_DIR}/banned.txt"
CONFIG_JAIL: Final = f"{CONFIG_BASE_DIR}/jailed.txt"
CONFIG_WHITELIST: Final = f"{CONFIG_BASE_DIR}/whitelisted.txt"
CONFIG_WHITELIST_USR: Final = f"{CONFIG_BASE_DIR}/whitelistedUsernames.txt"
CONFIG_PRICES_DB: Final = "charts/prices.db"
CONFIG_PRICES: Final = f"{CONFIG_BASE_DIR}/prices.json"
API_JSON_URI: Final = "api.json"
CONFIG_JAIL_DUMP: Final = "/home/debian/websites/poolsyncdata/jailed.json"
CONFIG_INVALID_KEYS: Final = f"{CONFIG_BASE_DIR}/notices/incorrect_miner_keys.json"
CONFIG_MINERCOUNT_EXCEEDED: Final = f"{CONFIG_BASE_DIR}/notices/minercount_exceeded.json"
CONFIG_VERIFIED_MINERS_EXCEEDED: Final = f"{CONFIG_BASE_DIR}/notices/verified_miners_exceeded.json"
MINI_PROXY: Final = "/home/debian/websites/poolsyncdata/pools/workers_mini-proxy-1.json"
MINI_PROXY_REWARDS: Final = "/home/debian/websites/poolsyncdata/pools/rewards_mini-proxy-1.json"
MINI_PROXY_CHAIN: Final = f"{CONFIG_BASE_DIR}/mini_proxy_blockchain.db"
HOSTNAME: Final = os.environ.get("HOSTNAME", "localhost")
DUCO_EMAIL: Final = os.environ.get("DUCO_EMAIL", "")
DUCO_PASS: Final = os.environ.get("DUCO_EMAIL_PASS", "")
DUCO_EMAIL_ALT: Final = DUCO_EMAIL
CAPTCHA_SECRET_KEY: Final = os.environ.get("CAPTCHA_SECRET_KEY", "")
WRAPPER_KEY: Final = os.environ.get("WRAPPER_KEY", "")

jail: list[str] = []


def admin_print(*messages: object) -> None:
    """Log a legacy administrative message."""
    logger.info(" ".join(str(message) for message in messages))


global_last_block_hash: Final = "ba29a15896fd2d792d5c4b60668bf2b9feebc51d"


def now() -> datetime:
    """Return the current local timestamp (naive, matching legacy `datetime.now()`)."""
    return datetime.now()


def _get_firewall() -> Firewall:
    global _firewall_backend
    if _firewall_backend is None:
        from duco_server.infra.firewall import Firewall

        _firewall_backend = Firewall.from_environment()
    return _firewall_backend


def temporary_ban(ip: str, reason: str = "None") -> bool:
    """Temporarily ban an IP through the configured csf-compatible backend."""
    try:
        result = _get_firewall().temporary_ban(ip)
    except Exception as exc:
        logger.warning("temporary_ban(%s) failed: %s", ip, exc)
        return False
    if result:
        logger.info("temporary_ban(%s) succeeded (%s)", ip, reason)
    return result


def perm_ban(ip: str) -> bool:
    """Permanently ban an IP through the configured csf-compatible backend."""
    try:
        result = _get_firewall().perm_ban(ip)
    except Exception as exc:
        logger.warning("perm_ban(%s) failed: %s", ip, exc)
        return False
    if result:
        logger.info("perm_ban(%s) succeeded", ip)
    return result


def _send_buy_finished_mail(username: str, amount: float) -> None:
    from duco_server.infra.mailer import Mailer, MailError, build_buy_finished_message

    recipient = _lookup_user_email(username)
    if not recipient:
        raise MailError(f"no email address for user {username}")
    Mailer.from_environment().send(build_buy_finished_message(recipient, username, amount))


def _get_mail_backend() -> Callable[[str, float], None]:
    global _mail_backend
    if _mail_backend is None:
        _mail_backend = _send_buy_finished_mail
    return _mail_backend


def buy_finished_mail(username: str, amount: float) -> bool:
    """Send the legacy purchase-finished email through the configured SMTP backend."""
    try:
        _get_mail_backend()(username, amount)
    except Exception as exc:
        logger.warning("buy_finished_mail(%s, %s) failed: %s", username, amount, exc)
        return False
    logger.info("buy_finished_mail(%s, %s) sent", username, amount)
    return True


def _run_coroutine[T](
    factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    coroutine = factory()
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coroutine).result()


async def _with_database[T](
    action: Callable[[Database], Awaitable[T]],
) -> T:
    from duco_server.config import get_admin_settings
    from duco_server.infra.db import Database as DatabaseClass

    settings = get_admin_settings()
    database = await DatabaseClass.connect(settings.database_url)
    try:
        return await action(database)
    finally:
        await database.close()


def _legacy_user_field(username: str, column: str) -> object:
    try:
        connection = sqlite3.connect(DATABASE, timeout=DB_TIMEOUT)
        try:
            row = connection.execute(
                f"SELECT {column} FROM Users WHERE username = ? LIMIT 1",  # noqa: S608
                (username,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return row[0]


def _lookup_user_email(username: str) -> str | None:
    async def lookup(database: Database) -> str | None:
        from duco_server.infra.repos.users import UserRepository

        return await UserRepository(database).get_email(username)

    try:
        return _run_coroutine(lambda: _with_database(lookup))
    except Exception:
        logger.debug("postgres email lookup failed for %s", username, exc_info=True)
    value = _legacy_user_field(username, "email")
    return None if value is None else str(value)


def user_exists(username: str) -> bool:
    """Check an account through PostgreSQL (fallback: SQLite read-model)."""

    async def query(database: Database) -> bool:
        from duco_server.infra.repos.users import UserRepository

        return await UserRepository(database).user_exists(username)

    try:
        return _run_coroutine(lambda: _with_database(query))
    except Exception:
        return _legacy_user_field(username, "username") is not None


def email_exists(email: str) -> bool:
    """Check an email through PostgreSQL (fallback: SQLite read-model)."""

    async def query(database: Database) -> bool:
        from duco_server.infra.repos.users import UserRepository

        return await UserRepository(database).email_exists(email)

    try:
        return _run_coroutine(lambda: _with_database(query))
    except Exception:
        try:
            connection = sqlite3.connect(DATABASE, timeout=DB_TIMEOUT)
            try:
                row = connection.execute(
                    "SELECT 1 FROM Users WHERE lower(email) = lower(?) LIMIT 1",
                    (email,),
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            return False
        return row is not None


def get_warnings(username: str) -> int:
    """Return the warning count through PostgreSQL (fallback: SQLite read-model)."""

    async def query(database: Database) -> int:
        from duco_server.infra.repos.users import UserRepository

        return await UserRepository(database).get_warnings(username)

    try:
        return _run_coroutine(lambda: _with_database(query))
    except Exception:
        value = _legacy_user_field(username, "warnings")
        try:
            return int(str(value)) if value is not None else 0
        except ValueError:
            return 0


def get_user_ips(username: str) -> list[str]:
    """Return IP accounts associated with a username through PostgreSQL."""

    async def query(database: Database) -> tuple[str, ...]:
        from duco_server.infra.repos.alts import AltsRepository

        return await AltsRepository(database).list_ips_for_username(username)

    try:
        return list(_run_coroutine(lambda: _with_database(query)))
    except Exception:
        logger.warning("get_user_ips(%s) failed", username, exc_info=True)
        return []


def alt_check(
    ip_addr: str,
    username: str,
    save: bool = True,
    legacy: bool = True,
) -> tuple[bool, str | None]:
    """Run the PostgreSQL alt-account check synchronously for legacy callers."""

    async def query(database: Database) -> tuple[bool, tuple[str, ...] | None]:
        from duco_server.infra.repos.alts import AltsRepository
        from duco_server.workers.alts import AltAccountChecker

        result = await AltAccountChecker(AltsRepository(database)).check_ip(
            ip_addr,
            username,
        )
        return result.is_alt, result.usernames

    try:
        is_alt, usernames = _run_coroutine(lambda: _with_database(query))
    except Exception:
        logger.warning("alt_check(%s, %s) failed", ip_addr, username, exc_info=True)
        return False, None
    if not is_alt and usernames is None:
        return False, None
    if usernames is None:
        return is_alt, None
    rendered = " ".join(usernames) if legacy else str(list(usernames))
    return is_alt, rendered


def acc_check(
    address: str,
    username: str,
    save: bool = True,
) -> tuple[bool, str | None]:
    """Run the PostgreSQL chain-account check synchronously for legacy callers."""

    async def query(database: Database) -> tuple[bool, str | None]:
        from duco_server.infra.repos.alts import AltsRepository
        from duco_server.workers.alts import AltAccountChecker

        result = await AltAccountChecker(AltsRepository(database)).check_chain_account(
            address,
            username,
        )
        return result.is_mismatch, result.existing_username

    try:
        return _run_coroutine(lambda: _with_database(query))
    except Exception:
        logger.warning("acc_check(%s, %s) failed", address, username, exc_info=True)
        return False, None


def update_last_ip_use(ip_addr: str) -> None:
    """Legacy IP-use bookkeeping hook (no-op in the new server)."""
    logger.debug("update_last_ip_use(%s) ignored", ip_addr)


def _warn_disabled(name: str, *args: object, **kwargs: object) -> bool:
    del args, kwargs
    logger.warning("%s requested but mail delivery is not configured", name)
    return False


def send_registration_email(username: str, email: str) -> bool:
    """Report a legacy registration email request."""
    del username, email
    return _warn_disabled("send_registration_email")


def send_ban_email(username: str) -> bool:
    """Report a legacy ban notification request."""
    del username
    return _warn_disabled("send_ban_email")


def protocol_ban(username: str, reason: str = "None") -> None:
    """Ban an account through PostgreSQL using the legacy hook name."""

    async def action(database: Database) -> bool:
        from duco_server.config import get_admin_settings
        from duco_server.gateway.sessions import SessionStore
        from duco_server.infra.redis import create_redis_client
        from duco_server.infra.repos.users import UserRepository

        updated = await UserRepository(database).set_ban(
            username,
            banned=True,
            reason=reason if reason and reason != "None" else "Legacy ban",
            actor="legacy-protocol",
        )
        if updated:
            redis = create_redis_client(get_admin_settings().redis_url)
            try:
                await SessionStore(redis).revoke_user_sessions(username)
            except Exception:
                logger.exception("protocol_ban(%s): failed to revoke sessions", username)
            finally:
                await redis.aclose()
        return updated

    try:
        if not _run_coroutine(lambda: _with_database(action)):
            logger.warning("protocol_ban(%s): user not found", username)
    except Exception:
        logger.warning("protocol_ban(%s) failed", username, exc_info=True)


def protocol_unban(username: str) -> None:
    """Unban an account through PostgreSQL using the legacy hook name."""

    async def action(database: Database) -> bool:
        from duco_server.infra.repos.users import UserRepository

        return await UserRepository(database).set_ban(
            username,
            banned=False,
            reason="None",
            actor="legacy-protocol",
        )

    try:
        if not _run_coroutine(lambda: _with_database(action)):
            logger.warning("protocol_unban(%s): user not found", username)
    except Exception:
        logger.warning("protocol_unban(%s) failed", username, exc_info=True)


def protocol_loved_verified_mail(username: str, admin: str) -> bool:
    """Report a legacy verified-mail request."""
    del username, admin
    return _warn_disabled("protocol_loved_verified_mail")


def protocol_submission_rejected_mail(username: str, admin: str) -> bool:
    """Report a legacy rejected-submission mail request."""
    del username, admin
    return _warn_disabled("protocol_submission_rejected_mail")


def protocol_submission_accepted_mail(
    username: str,
    admin: str,
    value: int,
) -> bool:
    """Report a legacy accepted-submission mail request."""
    del username, admin, value
    return _warn_disabled("protocol_submission_accepted_mail")


def protocol_verified_mail(username: str, admin: str) -> bool:
    """Report a legacy verification mail request."""
    del username, admin
    return _warn_disabled("protocol_verified_mail")


def protocol_unverified_mail(
    username: str,
    admin: str,
    reason: str = "",
) -> bool:
    """Report a legacy unverification mail request."""
    del username, admin, reason
    return _warn_disabled("protocol_unverified_mail")


def protocol_custom_entry(
    username: str,
    admin: str,
    reason: str = "",
) -> bool:
    """Report a legacy custom-entry mail request."""
    del username, admin, reason
    return _warn_disabled("protocol_custom_entry")


__all__ = [
    "API_JSON_URI",
    "BCRYPT_ROUNDS",
    "BLOCKCHAIN",
    "CAPTCHA_SECRET_KEY",
    "CONFIG_ALTS",
    "CONFIG_BANS",
    "CONFIG_BASE_DIR",
    "CONFIG_BLOCKS",
    "CONFIG_GIFT_CARDS",
    "CONFIG_INVALID_KEYS",
    "CONFIG_JAIL",
    "CONFIG_JAIL_DUMP",
    "CONFIG_LIMITS",
    "CONFIG_MINERAPI",
    "CONFIG_MINERCOUNT_EXCEEDED",
    "CONFIG_POOLS",
    "CONFIG_PRICES",
    "CONFIG_PRICES_DB",
    "CONFIG_TRANSACTIONS",
    "CONFIG_VERIFIED_MINERS_EXCEEDED",
    "CONFIG_WHITELIST",
    "CONFIG_WHITELIST_USR",
    "DATABASE",
    "DB_TIMEOUT",
    "DECIMALS",
    "DUCO_EMAIL",
    "DUCO_EMAIL_ALT",
    "DUCO_PASS",
    "HOSTNAME",
    "MINI_PROXY",
    "MINI_PROXY_CHAIN",
    "MINI_PROXY_REWARDS",
    "POOL_DATABASE",
    "SAVE_TIME",
    "SERVER_VER",
    "SOCKET_TIMEOUT",
    "WRAPPER_KEY",
    "acc_check",
    "admin_print",
    "alt_check",
    "buy_finished_mail",
    "email_exists",
    "get_user_ips",
    "get_warnings",
    "global_last_block_hash",
    "jail",
    "now",
    "perm_ban",
    "protocol_ban",
    "protocol_custom_entry",
    "protocol_loved_verified_mail",
    "protocol_submission_accepted_mail",
    "protocol_submission_rejected_mail",
    "protocol_unban",
    "protocol_unverified_mail",
    "protocol_verified_mail",
    "send_ban_email",
    "send_registration_email",
    "temporary_ban",
    "update_last_ip_use",
    "user_exists",
]
