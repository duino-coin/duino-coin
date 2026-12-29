"""Tests for SMTP mail delivery and legacy email templates."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage as StandardEmailMessage
from typing import ClassVar

import pytest
from pydantic import ValidationError

from duco_server.config import MailSettings
from duco_server.infra import mailer as mailer_module
from duco_server.infra.mailer import (
    BUY_FINISHED_SUBJECT,
    MailConfigurationError,
    Mailer,
    MailError,
    MailMessage,
    build_buy_finished_message,
)


class FakeSMTP:
    """Fake smtplib.SMTP recording calls and captured messages."""

    instances: ClassVar[list[FakeSMTP]] = []

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        context: object | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.ehlo_calls = 0
        self.starttls_calls = 0
        self.login_args: tuple[str, str] | None = None
        self.sent: list[StandardEmailMessage] = []
        self.quit_called = False
        self.login_error: Exception | None = None
        FakeSMTP.instances.append(self)

    def ehlo(self) -> None:
        self.ehlo_calls += 1

    def starttls(self, context: object | None = None) -> None:
        del context
        self.starttls_calls += 1

    def login(self, username: str, password: str) -> None:
        self.login_args = (username, password)
        if self.login_error is not None:
            raise self.login_error

    def send_message(self, message: StandardEmailMessage) -> None:
        self.sent.append(message)

    def quit(self) -> None:
        self.quit_called = True


def _mailer(*, port: int = 587, timeout: float = 15.0) -> Mailer:
    return Mailer(
        host="smtp.example.com",
        port=port,
        username="sender@example.com",
        password="secret",
        sender="sender@example.com",
        timeout_seconds=timeout,
    )


def test_send_uses_starttls_login_and_send_message(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances = []
    monkeypatch.setattr(mailer_module.smtplib, "SMTP", FakeSMTP)
    message = build_buy_finished_message("bob@example.com", "alice", 12.5)

    _mailer().send(message)

    assert len(FakeSMTP.instances) == 1
    server = FakeSMTP.instances[0]
    assert (server.host, server.port, server.timeout) == ("smtp.example.com", 587, 15.0)
    assert server.starttls_calls == 1
    assert server.ehlo_calls == 2
    assert server.login_args == ("sender@example.com", "secret")
    assert server.quit_called is True
    assert len(server.sent) == 1
    sent = server.sent[0]
    assert sent["To"] == "bob@example.com"
    assert sent["From"] == "sender@example.com"
    assert sent["Subject"] == BUY_FINISHED_SUBJECT


def test_send_uses_ssl_on_port_465(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances = []

    def fake_ssl(
        host: str,
        port: int,
        timeout: float | None = None,
        context: object | None = None,
    ) -> FakeSMTP:
        return FakeSMTP(host, port, timeout, context)

    monkeypatch.setattr(mailer_module.smtplib, "SMTP_SSL", fake_ssl)
    _mailer(port=465).send(MailMessage("bob@example.com", "hi", "<p>hi</p>"))

    server = FakeSMTP.instances[0]
    assert (server.host, server.port) == ("smtp.example.com", 465)
    assert server.starttls_calls == 0
    assert server.quit_called is True


def test_send_wraps_smtp_errors_and_quits(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances = []
    monkeypatch.setattr(mailer_module.smtplib, "SMTP", FakeSMTP)

    def failing_login(server: FakeSMTP, username: str, password: str) -> None:
        del username, password
        server.login_args = ("sender@example.com", "secret")
        raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

    monkeypatch.setattr(FakeSMTP, "login", failing_login)
    with pytest.raises(MailError, match="failed to send"):
        _mailer().send(MailMessage("bob@example.com", "hi", "<p>hi</p>"))
    assert FakeSMTP.instances[0].quit_called is True


def test_buy_finished_message_escapes_user_values() -> None:
    message = build_buy_finished_message("bob@example.com", "<script>", "10 & 20")

    assert "<script>" not in message.html_body
    assert "&lt;script&gt;" in message.html_body
    assert "10 &amp; 20" in message.html_body
    assert message.text_body is not None
    assert "&lt;script&gt;" in message.text_body


def test_mailer_rejects_header_injection_and_bad_recipient() -> None:
    with pytest.raises(MailError, match="recipient"):
        _mailer().send(MailMessage("bob@example.com\r\nBcc: eve@example.com", "hi", "x"))

    with pytest.raises(MailError, match="malformed"):
        _mailer().send(MailMessage("not-an-email", "hi", "x"))


def test_mailer_from_settings_requires_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = MailSettings(_env_file=None)
    with pytest.raises(MailConfigurationError, match="SMTP_HOST"):
        Mailer.from_settings(empty)

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("DUCO_EMAIL", "sender@example.com")
    monkeypatch.setenv("DUCO_EMAIL_PASS", "secret")
    monkeypatch.setenv("SMTP_TIMEOUT_SECONDS", "20")
    settings = MailSettings(_env_file=None)
    mailer = Mailer.from_settings(settings)

    assert mailer.host == "smtp.example.com"
    assert mailer.port == 587
    assert mailer.username == "sender@example.com"
    assert mailer.sender == "sender@example.com"
    assert mailer.timeout_seconds == 20.0
    assert "secret" not in repr(mailer)

    monkeypatch.setenv("SMTP_PORT", "70000")
    with pytest.raises(ValidationError, match="SMTP_PORT"):
        MailSettings(_env_file=None)


def test_mailer_rejects_invalid_configuration_values() -> None:
    with pytest.raises(ValueError, match="host"):
        Mailer("", 587, "u", "p", "s")
    with pytest.raises(ValueError, match="password"):
        Mailer("h", 587, "u", "", "s")
    with pytest.raises(ValueError, match="port"):
        Mailer("h", 0, "u", "p", "s")
    with pytest.raises(ValueError, match="timeout"):
        Mailer("h", 587, "u", "p", "s", 0)
    with pytest.raises(ValueError, match="host"):
        Mailer(" bad ", 587, "u", "p", "s")


def test_mail_message_dataclass_defaults() -> None:
    message = MailMessage("bob@example.com", "hi", "<p>hi</p>")
    assert message.text_body is None
