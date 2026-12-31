"""Async runtime selection: use uvloop when installed on the platform."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from importlib import import_module
from types import ModuleType
from typing import Any, cast


def _load_uvloop() -> ModuleType | None:
    try:
        return import_module("uvloop")
    except ImportError:
        return None


_UVLOOP: ModuleType | None = _load_uvloop()


def uvloop_available() -> bool:
    """Return whether uvloop is importable in this environment."""
    return _UVLOOP is not None


def run_async[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on uvloop when available, falling back to asyncio.run."""
    if _UVLOOP is not None:
        runner = getattr(_UVLOOP, "run", None)
        if callable(runner):
            return cast(T, runner(coroutine))
    return asyncio.run(coroutine)
