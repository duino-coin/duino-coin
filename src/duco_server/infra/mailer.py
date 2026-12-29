"""SMTP email delivery with reusable templates."""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage as StandardEmailMessage
from html import escape
from typing import Final

from duco_server.config import MailSettings, get_mail_settings

DEFAULT_SMTP_TIMEOUT_SECONDS: Final = 15.0
BUY_FINISHED_SUBJECT: Final = "Your DUCO buy request is done!"
BUY_FINISHED_HTML_TEMPLATE: Final = (
    "<html><body>"
    "<p>Hello {username},</p>"
    "<p>Your DUCO buy request for <strong>{amount} DUCO</strong> is done!</p>"
    "<p>Thank you for using Duino-Coin.</p>"
    "</body></html>"
)
BUY_FINISHED_TEXT_TEMPLATE: Final = (
    "Hello {username},\n"
    "Your DUCO buy request for {amount} DUCO is done!\n"
    "Thank you for using Duino-Coin.\n"
)


class MailError(RuntimeError):
    """Email delivery failed or could not be configured."""


class MailConfigurationError(MailError):
    """Required SMTP credentials/recipient settings are missing."""


@dataclass(frozen=True, slots=True)
class MailMessage:
    """Rendered email ready for SMTP delivery."""

    recipient: str
    subject: str
    html_body: str
    text_body: str | None = None


@dataclass(frozen=True, slots=True)
class Mailer:
    """Send HTML/text emails through an authenticated SMTP server."""

    host: str
    port: int
    username: str
    password: str = field(repr=False)
    sender: str
    timeout_seconds: float = DEFAULT_SMTP_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        for name, value in (
            ("host", self.host),
            ("username", self.username),
            ("sender", self.sender),
        ):
            if (
                not value
                or value.strip() != value
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
            ):
                raise ValueError(f"mail {name} must be a non-empty single line")
        if not self.password:
            raise ValueError("mail password must not be empty")
        if not 1 <= self.port <= 65535:
            raise ValueError("mail port must be between 1 and 65535")
        if self.timeout_seconds <= 0:
            raise ValueError("mail timeout must be positive")

    @classmethod
    def from_settings(cls, settings: MailSettings) -> Mailer:
        """Build a mailer from SMTP_*/DUCO_EMAIL settings or raise configuration error."""
        host = settings.smtp_host
        username = settings.smtp_user or settings.duco_email
        sender = settings.duco_email or settings.smtp_user
        password_secret = settings.smtp_password or settings.duco_email_pass
        if host is None or not username or not sender or password_secret is None:
            raise MailConfigurationError(
                "SMTP_HOST, SMTP_USER/DUCO_EMAIL and SMTP_PASSWORD/DUCO_EMAIL_PASS are required"
            )
        password = password_secret.get_secret_value()
        if not password:
            raise MailConfigurationError("SMTP password must not be empty")
        return cls(
            host=host,
            port=settings.smtp_port,
            username=username,
            password=password,
            sender=sender,
            timeout_seconds=settings.smtp_timeout_seconds,
        )

    @classmethod
    def from_environment(cls) -> Mailer:
        """Build a mailer from cached process mail settings."""
        return cls.from_settings(get_mail_settings())

    def send(self, message: MailMessage) -> None:
        """Deliver one message using STARTTLS (or SMTP_SSL on port 465)."""
        standard = self._build_standard_message(message)
        context = ssl.create_default_context()
        try:
            if self.port == 465:
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    self.host,
                    self.port,
                    timeout=self.timeout_seconds,
                    context=context,
                )
            else:
                server = smtplib.SMTP(
                    self.host,
                    self.port,
                    timeout=self.timeout_seconds,
                )
            try:
                if self.port != 465:
                    server.ehlo()
                    server.starttls(context=context)
                    server.ehlo()
                server.login(self.username, self.password)
                server.send_message(standard)
            finally:
                server.quit()
        except (OSError, smtplib.SMTPException, ValueError) as exc:
            raise MailError(f"failed to send email: {exc}") from exc

    def _build_standard_message(self, message: MailMessage) -> StandardEmailMessage:
        _validate_header_value(message.recipient, "recipient")
        _validate_header_value(message.subject, "subject")
        if "@" not in message.recipient:
            raise MailError("recipient email address is malformed")
        standard = StandardEmailMessage()
        standard["Subject"] = message.subject
        standard["From"] = self.sender
        standard["To"] = message.recipient
        if message.text_body is not None:
            standard.set_content(message.text_body)
            standard.add_alternative(message.html_body, subtype="html")
        else:
            standard.set_content(message.html_body, subtype="html")
        return standard


def build_buy_finished_message(
    recipient: str,
    username: str,
    amount: float | str,
) -> MailMessage:
    """Render the legacy purchase-finished notification email."""
    safe_username = escape(str(username))
    safe_amount = escape(str(amount))
    html_body = BUY_FINISHED_HTML_TEMPLATE.format(
        username=safe_username,
        amount=safe_amount,
    )
    text_body = BUY_FINISHED_TEXT_TEMPLATE.format(
        username=safe_username,
        amount=safe_amount,
    )
    return MailMessage(
        recipient=recipient,
        subject=BUY_FINISHED_SUBJECT,
        html_body=html_body,
        text_body=text_body,
    )


def _validate_header_value(value: str, name: str) -> None:
    if not value or any(char in value for char in "\r\n") or "\x00" in value:
        raise MailError(f"invalid email {name}")
