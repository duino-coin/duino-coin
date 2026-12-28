"""Miscellaneous handlers: VER, PING, MOTD and legacy command responses."""

from typing import Final

DEFAULT_MOTD: Final = "Welcome to Duino-Coin!"


def _validate_single_line(value: str, name: str) -> str:
    if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{name} must be a non-empty single line")
    return value


class MiscHandler:
    """Return static protocol responses for VER, PING and MOTD."""

    def __init__(
        self,
        *,
        server_ver: str = "2.0.0",
        motd: str = DEFAULT_MOTD,
    ) -> None:
        self._server_ver = _validate_single_line(server_ver, "server version")
        self._motd = _validate_single_line(motd, "MOTD")

    def handle_ver(self) -> str:
        """Return the announced server version."""
        return self._server_ver

    def handle_ping(self) -> str:
        """Return the legacy ping response."""
        return "Pong!"

    def handle_motd(self) -> str:
        """Return the message of the day."""
        return self._motd
