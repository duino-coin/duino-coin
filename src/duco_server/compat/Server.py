"""Facade re-exporting the symbols the REST API imports from Server.py.

No heavy side effects on import: no database, Redis, network or subprocess
connections are opened. Legacy functions perform no shell commands; moderation
and mail hooks log and report that their external backends are not configured
unless a real backend is available.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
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
NodeS_Overide: Final = os.environ.get("NODES_OVERRIDE", "")
CAPTCHA_SECRET_KEY: Final = os.environ.get("CAPTCHA_SECRET_KEY", "")

jail: list[str] = []
global_last_block_hash: Final = "ba29a15896fd2d792d5c4b60668bf2b9feebc51d"


def now() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(UTC)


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


def _lookup_user_email(username: str) -> str | None:
    try:
        connection = sqlite3.connect(DATABASE, timeout=DB_TIMEOUT)
        try:
            row = connection.execute(
                "SELECT email FROM Users WHERE username = ?",
                (username,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    return str(row[0])


def user_exists(username: str) -> bool:
    """Check the legacy SQLite user read-model for a username."""
    try:
        connection = sqlite3.connect(DATABASE, timeout=DB_TIMEOUT)
        try:
            row = connection.execute(
                "SELECT 1 FROM Users WHERE username = ? LIMIT 1",
                (username,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return row is not None


def email_exists(email: str) -> bool:
    """Check the legacy SQLite user read-model for an email address."""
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
    """Return the warning count for a username from the legacy read-model."""
    try:
        connection = sqlite3.connect(DATABASE, timeout=DB_TIMEOUT)
        try:
            row = connection.execute(
                "SELECT warnings FROM Users WHERE username = ? LIMIT 1",
                (username,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row is not None and row[0] is not None else 0


def get_user_ips(username: str) -> list[str]:
    """Return legacy IP accounts associated with a username."""
    try:
        connection = sqlite3.connect(CONFIG_ALTS, timeout=DB_TIMEOUT)
        try:
            rows = connection.execute(
                "SELECT ip_addr FROM alt_accounts WHERE usernames LIKE ?",
                (f"%{username}%",),
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return []
    return [str(row[0]) for row in rows if row and row[0]]


def alt_check(
    ip_addr: str,
    username: str,
    save: bool = True,
    legacy: bool = True,
) -> tuple[bool, str | None]:
    """Safe legacy alt-account hook (checks are handled asynchronously by workers)."""
    del ip_addr, username, save, legacy
    return False, None


def acc_check(
    address: str,
    username: str,
    save: bool = True,
) -> tuple[bool, str | None]:
    """Safe legacy chain-account hook (checks are handled by workers)."""
    del address, username, save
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
    """Report a legacy protocol ban request."""
    del username, reason
    _warn_disabled("protocol_ban")


def protocol_unban(username: str) -> None:
    """Report a legacy protocol unban request."""
    del username
    _warn_disabled("protocol_unban")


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
    "NodeS_Overide",
    "acc_check",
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
