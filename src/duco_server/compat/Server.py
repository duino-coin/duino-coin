"""Facade re-exporting the symbols the REST API imports from Server.py.

No heavy side effects on import: no database, Redis, network or subprocess
connections are opened. Legacy functions perform no shell commands; moderation
hooks log and report that their external backends are not configured.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from duco_server.infra.firewall import Firewall

logger = logging.getLogger(__name__)

_firewall_backend: Firewall | None = None
_mail_backend: Callable[[str, float], None] | None = None

DB_TIMEOUT: Final = 5
SERVER_VER: Final = 3.0

CONFIG_BASE_DIR: Final = "config"
DATABASE: Final = f"{CONFIG_BASE_DIR}/crypto_database.db"
POOL_DATABASE: Final = f"{CONFIG_BASE_DIR}/pools_database.db"
BLOCKCHAIN: Final = f"{CONFIG_BASE_DIR}/duino_blockchain.db"
CONFIG_TRANSACTIONS: Final = f"{CONFIG_BASE_DIR}/transactions.db"
CONFIG_BLOCKS: Final = f"{CONFIG_BASE_DIR}/foundBlocks.db"
CONFIG_MINERAPI: Final = f"{CONFIG_BASE_DIR}/minerapi.db"
CONFIG_ALTS: Final = f"{CONFIG_BASE_DIR}/alt_accounts.db"
CONFIG_BANS: Final = f"{CONFIG_BASE_DIR}/banned.txt"
CONFIG_JAIL: Final = f"{CONFIG_BASE_DIR}/jailed.txt"
CONFIG_WHITELIST: Final = f"{CONFIG_BASE_DIR}/whitelisted.txt"
CONFIG_WHITELIST_USR: Final = f"{CONFIG_BASE_DIR}/whitelistedUsernames.txt"
CONFIG_PRICES_DB: Final = f"{CONFIG_BASE_DIR}/prices.json"
CONFIG_PRICES: Final = CONFIG_PRICES_DB
CONFIG_LIMITS: Final = f"{CONFIG_BASE_DIR}/limits.db"
API_JSON_URI: Final = "api.json"
CONFIG_JAIL_DUMP: Final = "jailed.json"


def _get_firewall() -> Firewall:
    global _firewall_backend
    if _firewall_backend is None:
        from duco_server.infra.firewall import Firewall

        _firewall_backend = Firewall.from_environment()
    return _firewall_backend


def temporary_ban(ip: str) -> bool:
    """Temporarily ban an IP through the configured csf-compatible backend."""
    try:
        result = _get_firewall().temporary_ban(ip)
    except Exception as exc:
        logger.warning("temporary_ban(%s) failed: %s", ip, exc)
        return False
    if result:
        logger.info("temporary_ban(%s) succeeded", ip)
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


def _run_lookup(coroutine: Coroutine[object, object, str | None]) -> str | None:
    """Run the email lookup even when called inside an active event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(asyncio.run, coroutine)
        return future.result()


async def _lookup_user_email(username: str) -> str | None:
    from duco_server.config import get_admin_settings
    from duco_server.infra.db import Database
    from duco_server.infra.repos.users import UserRepository

    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        return await UserRepository(database).get_email(username)
    finally:
        await database.close()


def _send_buy_finished_mail(username: str, amount: float) -> None:
    from duco_server.infra.mailer import Mailer, MailError, build_buy_finished_message

    recipient = _run_lookup(_lookup_user_email(username))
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


__all__ = [
    "API_JSON_URI",
    "BLOCKCHAIN",
    "CONFIG_ALTS",
    "CONFIG_BANS",
    "CONFIG_BASE_DIR",
    "CONFIG_BLOCKS",
    "CONFIG_JAIL",
    "CONFIG_JAIL_DUMP",
    "CONFIG_LIMITS",
    "CONFIG_MINERAPI",
    "CONFIG_PRICES",
    "CONFIG_PRICES_DB",
    "CONFIG_TRANSACTIONS",
    "CONFIG_WHITELIST",
    "CONFIG_WHITELIST_USR",
    "DATABASE",
    "DB_TIMEOUT",
    "POOL_DATABASE",
    "SERVER_VER",
    "buy_finished_mail",
    "perm_ban",
    "temporary_ban",
]
