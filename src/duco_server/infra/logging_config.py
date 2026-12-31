"""Structured JSON logging and correlation-id context helpers."""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import threading
from collections.abc import Callable
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from redis import Redis

_correlation_id: Final[ContextVar[str | None]] = ContextVar(
    "correlation_id",
    default=None,
)
_STANDARD_RECORD_ATTRS: Final = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__
) | {"message", "asctime"}

LOG_STREAM_NAME: Final = "duco:logs"
LOG_STREAM_MAXLEN: Final = 5000
_LOG_QUEUE_MAXSIZE: Final = 2000
_LOG_WRITER_JOIN_TIMEOUT: Final = 1.0
type ClientFactory = Callable[[], Redis]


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


class RedisLogHandler(logging.Handler):
    """Publish formatted log records to a capped Redis stream without blocking."""

    def __init__(
        self,
        redis_url: str,
        *,
        stream: str = LOG_STREAM_NAME,
        maxlen: int = LOG_STREAM_MAXLEN,
        client_factory: ClientFactory | None = None,
    ) -> None:
        super().__init__()
        self._stream = stream
        self._maxlen = maxlen
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=_LOG_QUEUE_MAXSIZE)
        self._client_factory = client_factory or _default_client_factory(redis_url)
        self._thread = threading.Thread(
            target=self._run,
            name="duco-log-stream",
            daemon=True,
        )
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        """Queue one formatted record, dropping lines if the queue is saturated."""
        try:
            line = self.format(record)
        except Exception:
            self.handleError(record)
            return
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(line)

    def _run(self) -> None:
        client: Redis | None = None
        while True:
            try:
                line = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            if client is None:
                with contextlib.suppress(Exception):
                    client = self._client_factory()
                if client is None:
                    continue
            try:
                client.xadd(
                    self._stream,
                    {"line": line},
                    maxlen=self._maxlen,
                    approximate=True,
                )
            except Exception:
                with contextlib.suppress(Exception):
                    client.close()
                client = None
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()

    def close(self) -> None:
        """Stop the writer thread after draining queued lines."""
        super().close()
        if not self._thread.is_alive():
            return
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            return
        self._thread.join(timeout=_LOG_WRITER_JOIN_TIMEOUT)


def _default_client_factory(redis_url: str) -> ClientFactory:
    def create() -> Redis:
        return Redis.from_url(
            redis_url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
            decode_responses=True,
        )

    return create


def configure_logging(
    level: str | int = logging.INFO,
    *,
    log_file: str | None = None,
    redis_url: str | None = None,
) -> None:
    """Configure root logging as JSON to stdout, optional file and Redis stream."""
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
    if redis_url:
        redis_handler = RedisLogHandler(redis_url)
        redis_handler.setFormatter(formatter)
        handlers.append(redis_handler)
    root = logging.getLogger()
    root.handlers.clear()
    for handler in handlers:
        root.addHandler(handler)
    if isinstance(level, str):
        root.setLevel(level.upper())
    else:
        root.setLevel(level)
