"""Tests for the REST API compatibility facade."""

import logging

import pytest

from duco_server.compat import Server
from duco_server.infra.firewall import FirewallError
from duco_server.infra.mailer import MailError


class FakeFirewall:
    """Firewall fake recording ban hook calls."""

    def __init__(self, *, result: bool = True, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def temporary_ban(self, ip: str) -> bool:
        self.calls.append(("temporary", ip))
        if self.error is not None:
            raise self.error
        return self.result

    def perm_ban(self, ip: str) -> bool:
        self.calls.append(("permanent", ip))
        if self.error is not None:
            raise self.error
        return self.result


def test_compat_server_now_is_naive_local_like_legacy() -> None:
    timestamp = Server.now()
    assert timestamp.tzinfo is None


def test_compat_server_exports_legacy_constants() -> None:
    assert Server.DB_TIMEOUT == 3
    assert Server.SERVER_VER == 4.0
    assert isinstance(Server.WRAPPER_KEY, str)
    assert callable(Server.admin_print)
    assert not hasattr(Server, "NodeS_Overide")
    assert "NodeS_Overide" not in Server.__all__
    assert Server.CONFIG_MINERAPI == "config/minerapi.db"
    assert Server.CONFIG_TRANSACTIONS == "config/transactions.db"
    assert Server.CONFIG_ALTS == "config/alt_accounts.db"
    assert Server.CONFIG_LIMITS == "config/limits.db"
    assert Server.CONFIG_PRICES_DB == "charts/prices.db"
    assert Server.API_JSON_URI == "api.json"
    assert Server.CONFIG_JAIL_DUMP == "/home/debian/websites/poolsyncdata/jailed.json"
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


def test_compat_server_hooks_delegate_to_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = FakeFirewall()
    mail_calls: list[tuple[str, float]] = []
    monkeypatch.setattr(Server, "_firewall_backend", firewall)
    monkeypatch.setattr(
        Server,
        "_mail_backend",
        lambda username, amount: mail_calls.append((username, amount)),
    )

    assert Server.temporary_ban("192.0.2.1") is True
    assert Server.perm_ban("192.0.2.2") is True
    assert Server.buy_finished_mail("alice", 10.5) is True

    assert firewall.calls == [("temporary", "192.0.2.1"), ("permanent", "192.0.2.2")]
    assert mail_calls == [("alice", 10.5)]


def test_compat_server_hooks_return_false_when_whitelisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = FakeFirewall(result=False)
    monkeypatch.setattr(Server, "_firewall_backend", firewall)

    assert Server.temporary_ban("192.0.2.1") is False
    assert Server.perm_ban("192.0.2.1") is False


def test_compat_server_hooks_fail_closed_and_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="duco_server.compat.Server")
    monkeypatch.setattr(
        Server,
        "_firewall_backend",
        FakeFirewall(error=FirewallError("firewall down")),
    )

    def failing_mail(username: str, amount: float) -> None:
        del username, amount
        raise MailError("smtp down")

    monkeypatch.setattr(Server, "_mail_backend", failing_mail)

    assert Server.temporary_ban("192.0.2.1") is False
    assert Server.perm_ban("192.0.2.1") is False
    assert Server.buy_finished_mail("alice", 10.5) is False

    assert len(caplog.records) == 3
    assert all(record.levelno == logging.WARNING for record in caplog.records)
