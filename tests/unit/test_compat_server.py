"""Tests for the REST API compatibility facade."""

import logging

import pytest

from duco_server.compat import Server


def test_compat_server_exports_legacy_constants() -> None:
    assert Server.DB_TIMEOUT == 5
    assert Server.SERVER_VER == 3.0
    assert Server.CONFIG_MINERAPI == "config/minerapi.db"
    assert Server.CONFIG_TRANSACTIONS == "config/transactions.db"
    assert Server.CONFIG_ALTS == "config/alt_accounts.db"
    assert Server.CONFIG_LIMITS == "config/limits.db"
    assert Server.CONFIG_PRICES_DB == "config/prices.json"
    assert Server.API_JSON_URI == "api.json"
    assert Server.CONFIG_JAIL_DUMP == "jailed.json"
    for symbol in (
        "DB_TIMEOUT",
        "CONFIG_MINERAPI",
        "SERVER_VER",
        "buy_finished_mail",
        "CONFIG_PRICES_DB",
        "CONFIG_TRANSACTIONS",
        "API_JSON_URI",
        "temporary_ban",
        "CONFIG_LIMITS",
        "CONFIG_ALTS",
    ):
        assert symbol in Server.__all__
        assert hasattr(Server, symbol)


def test_compat_server_hooks_are_safe_noops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="duco_server.compat.Server")

    assert Server.temporary_ban("192.0.2.1") is False
    assert Server.perm_ban("192.0.2.1") is False
    assert Server.buy_finished_mail("alice", 10.5) is False

    assert len(caplog.records) == 3
    assert all(record.levelno == logging.WARNING for record in caplog.records)
