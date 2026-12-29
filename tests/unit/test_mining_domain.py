"""Tests for mining domain validation."""

from dataclasses import replace

import pytest

from duco_server.domain.mining import InvalidMinerSessionError, MinerHeartbeat


def test_miner_heartbeat_defaults() -> None:
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice")

    assert heartbeat.hashrate == 0.0
    assert heartbeat.accepted == 0
    assert heartbeat.rejected == 0
    assert heartbeat.ping == 0
    assert heartbeat.ip is None


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("thread_id", ""),
        ("thread_id", " thread-1 "),
        ("thread_id", "bad\nthread"),
        ("thread_id", "x" * 256),
        ("username", "bad name"),
        ("hashrate", -1),
        ("hashrate", float("nan")),
        ("hashrate", float("inf")),
        ("sharetime", -0.1),
        ("accepted", -1),
        ("rejected", True),
        ("diff", -1),
        ("threads", 0),
        ("kolkaid", -1),
        ("ping", -1),
        ("sharerate", -1),
        ("software", ""),
        ("software", "bad\nsoftware"),
        ("software", "x" * 257),
        ("ip", "not-an-ip"),
    ],
)
def test_miner_heartbeat_rejects_invalid_fields(field_name: str, value: object) -> None:
    valid = MinerHeartbeat(thread_id="thread-1", username="alice")

    with pytest.raises(InvalidMinerSessionError):
        replace(valid, **{field_name: value})


def test_miner_heartbeat_accepts_ipv6() -> None:
    heartbeat = MinerHeartbeat(thread_id="thread-1", username="alice", ip="2001:db8::1")

    assert heartbeat.ip == "2001:db8::1"
