"""Tests for VER, PING and MOTD handlers."""

import pytest

from duco_server.gateway.handlers.misc import DEFAULT_MOTD, MiscHandler


def test_misc_handler_responses() -> None:
    handler = MiscHandler(server_ver="2.1.0", motd="Hello miners")
    assert handler.handle_ver() == "2.1.0"
    assert handler.handle_ping() == "Pong!"
    assert handler.handle_motd() == "Hello miners"


def test_misc_handler_defaults() -> None:
    handler = MiscHandler()
    assert handler.handle_ver() == "2.0.0"
    assert handler.handle_motd() == DEFAULT_MOTD


@pytest.mark.parametrize("value", ["", "line\nbreak", "line\rbreak", "tab\there"])
def test_misc_handler_rejects_multiline_or_empty_values(value: str) -> None:
    with pytest.raises(ValueError, match="server version"):
        MiscHandler(server_ver=value)
    with pytest.raises(ValueError, match="MOTD"):
        MiscHandler(motd=value)
