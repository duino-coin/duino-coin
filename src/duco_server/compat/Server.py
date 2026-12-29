"""Facade re-exporting the symbols the REST API imports from Server.py.

No heavy side effects on import: no database, Redis, network or subprocess
connections are opened. Legacy functions perform no shell commands; moderation
hooks log and report that their external backends are not configured.
"""

from __future__ import annotations

import logging
from typing import Final

logger = logging.getLogger(__name__)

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


def temporary_ban(ip: str) -> bool:
    """Report a legacy temporary-ban request without invoking a shell backend."""
    logger.warning(
        "temporary_ban(%s) requested but no firewall backend is configured",
        ip,
    )
    return False


def perm_ban(ip: str) -> bool:
    """Report a legacy permanent-ban request without invoking a shell backend."""
    logger.warning(
        "perm_ban(%s) requested but no firewall backend is configured",
        ip,
    )
    return False


def buy_finished_mail(username: str, amount: float) -> bool:
    """Report a legacy buy-confirmation mail request without sending email."""
    logger.warning(
        "buy_finished_mail(%s, %s) requested but mail delivery is not configured",
        username,
        amount,
    )
    return False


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
