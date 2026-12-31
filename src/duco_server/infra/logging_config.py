"""Structured JSON logging and correlation-id context helpers."""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

_correlation_id: Final[ContextVar[str | None]] = ContextVar(
    "correlation_id",
    default=None,
)
_STANDARD_RECORD_ATTRS: Final = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__
) | {"message", "asctime"}


def new_correlation_id() -> str:
    """Create a new random correlation id."""
    return uuid4().hex


def set_correlation_id(value: str | None = None) -> Token[str | None]:
    """Bind a correlation id for the current async task/context."""
    return _correlation_id.set(value or new_correlation_id())


def reset_correlation_id(token: Token[str | None]) -> None:
    """Restore the previous correlation id context."""
    _correlation_id.reset(token)


def get_correlation_id() -> str | None:
    """Return the correlation id bound to the current context, if any."""
    return _correlation_id.get()


class JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "component": str(getattr(record, "component", record.name)),
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": str(get_correlation_id() or ""),
        }
        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            if key in ("component", "correlation_id"):
                continue
            if key == "taskName":
                continue
            payload[key] = value
        if isinstance(record.exc_info, tuple):
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info is not None:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(
    level: str | int = logging.INFO,
    *,
    log_file: str | None = None,
) -> None:
    """Configure root logging as JSON, optionally also appending to a file."""
    formatter = JsonFormatter()
    handlers: list[logging.Handler] = []
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    handlers.append(console)
    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)
    root = logging.getLogger()
    root.handlers.clear()
    for handler in handlers:
        root.addHandler(handler)
    if isinstance(level, str):
        root.setLevel(level.upper())
    else:
        root.setLevel(level)
