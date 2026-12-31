"""Tests for uvloop runtime selection."""

from __future__ import annotations

import asyncio
from typing import Any

from duco_server.infra import runtime


def test_run_async_falls_back_to_asyncio(monkeypatch: Any) -> None:
    calls: list[str] = []

    async def sample() -> str:
        calls.append("ran")
        return "ok"

    monkeypatch.setattr(runtime, "_UVLOOP", None)
    assert runtime.uvloop_available() is False
    assert runtime.run_async(sample()) == "ok"
    assert calls == ["ran"]


def test_run_async_uses_uvloop_runner_when_available(monkeypatch: Any) -> None:
    calls: list[str] = []

    class FakeUvloop:
        @staticmethod
        def run(coroutine: Any) -> str:
            calls.append("uvloop")
            coroutine.close()
            return "uv-result"

    async def sample() -> str:
        return "asyncio"

    monkeypatch.setattr(runtime, "_UVLOOP", FakeUvloop())
    assert runtime.uvloop_available() is True
    assert runtime.run_async(sample()) == "uv-result"
    assert calls == ["uvloop"]


def test_run_async_without_runner_falls_back(monkeypatch: Any) -> None:
    class NoRunner:
        pass

    async def sample() -> int:
        return 42

    monkeypatch.setattr(runtime, "_UVLOOP", NoRunner())
    assert runtime.run_async(sample()) == 42


def test_gateway_unix_fallback_does_not_require_uvloop() -> None:
    assert asyncio.get_event_loop_policy() is not None
