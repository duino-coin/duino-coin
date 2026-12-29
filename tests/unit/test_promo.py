"""Tests for the rate-limited promotional email queue worker."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from duco_server.gateway.ratelimit import RateLimitPolicy, RateLimitResult
from duco_server.infra.mailer import MailError, MailMessage
from duco_server.infra.redis import promo_failed_key, promo_queue_key
from duco_server.workers.promo import (
    DEFAULT_PROMO_INTERVAL_SECONDS,
    PromoEmail,
    PromoQueue,
    PromoRunResult,
    PromoWorker,
    build_parser,
)


class FakeRedis:
    """Minimal Redis list fake used by PromoQueue tests."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}

    async def rpush(self, key: str, value: str) -> int:
        bucket = self.lists.setdefault(key, [])
        bucket.append(value)
        return len(bucket)

    async def lpop(self, key: str) -> str | None:
        bucket = self.lists.get(key, [])
        if not bucket:
            return None
        return bucket.pop(0)

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))


@dataclass
class FakeLimiter:
    """Rate limiter fake returning a configured decision."""

    result: RateLimitResult = field(
        default_factory=lambda: RateLimitResult(
            allowed=True,
            remaining=9,
            retry_after_seconds=0,
        )
    )
    calls: list[tuple[str, str, RateLimitPolicy]] = field(default_factory=list)

    async def check(
        self,
        scope: str,
        identifier: str,
        *,
        policy: RateLimitPolicy,
        cost: int = 1,
    ) -> RateLimitResult:
        del cost
        self.calls.append((scope, identifier, policy))
        return self.result


@dataclass
class FakeMailer:
    """Mailer fake recording sent messages or raising a configured error."""

    error: Exception | None = None
    messages: list[MailMessage] = field(default_factory=list)

    def send(self, message: MailMessage) -> None:
        if self.error is not None:
            raise self.error
        self.messages.append(message)


def _email(**overrides: Any) -> PromoEmail:
    values: dict[str, Any] = {
        "recipient": "bob@example.com",
        "username": "alice",
        "subject": "Promo",
        "html_body": "<p>Hello</p>",
        "text_body": "Hello",
    }
    values.update(overrides)
    return PromoEmail(**values)


def _worker(
    queue: PromoQueue,
    mailer: FakeMailer,
    limiter: FakeLimiter,
    *,
    max_attempts: int = 3,
    interval_seconds: float = 30.0,
) -> PromoWorker:
    return PromoWorker(
        queue=queue,
        mailer=mailer,  # type: ignore[arg-type]
        rate_limiter=limiter,  # type: ignore[arg-type]
        policy=RateLimitPolicy(capacity=2, refill_per_second=0.5),
        max_attempts=max_attempts,
        interval_seconds=interval_seconds,
    )


def test_promo_email_payload_roundtrip_and_validation() -> None:
    email = _email(attempts=2)
    payload = email.to_payload()

    assert PromoEmail.from_payload(payload) == email

    with pytest.raises(ValueError, match="recipient"):
        _email(recipient="not-an-email")
    with pytest.raises(ValueError, match="subject"):
        _email(subject="bad\nsubject")
    with pytest.raises(ValueError, match="username"):
        _email(username="bad name")
    with pytest.raises(ValueError, match="html_body"):
        _email(html_body="")
    with pytest.raises(ValueError, match="text_body"):
        _email(text_body="")
    with pytest.raises(ValueError, match="attempts"):
        _email(attempts=-1)
    with pytest.raises(ValueError, match="attempts"):
        _email(attempts=True)

    bad_payloads: list[object] = [
        [],
        {"recipient": "bob@example.com"},
        {**payload, "extra": "x"},
        {**payload, "text_body": 1},
        {**payload, "attempts": "1"},
    ]
    for bad in bad_payloads:
        with pytest.raises(ValueError, match="promo"):
            PromoEmail.from_payload(bad)


async def test_promo_queue_enqueue_dequeue_requeue_and_dead_letter() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    email = _email()

    assert await queue.size() == 0
    assert await queue.dequeue() is None
    assert await queue.enqueue(email) == 1

    raw = await queue.dequeue()
    assert raw is not None
    assert PromoEmail.from_payload(json.loads(raw)) == email
    assert await queue.size() == 0

    assert await queue.requeue(email.next_attempt()) == 1
    retry_raw = await queue.dequeue()
    assert retry_raw is not None
    assert PromoEmail.from_payload(json.loads(retry_raw)).attempts == 1

    assert await queue.dead_letter("{bad", "invalid json") == 1
    assert await queue.failed_size() == 1
    failed_raw = redis.lists[promo_failed_key()][0]
    assert json.loads(failed_raw) == {"raw": "{bad", "reason": "invalid json"}
    assert promo_queue_key() == "promo:queue"


async def test_worker_sends_queued_email_after_rate_limit_check() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    await queue.enqueue(_email())
    mailer = FakeMailer()
    limiter = FakeLimiter()
    worker = _worker(queue, mailer, limiter)

    result = await worker.run_once()

    assert result == PromoRunResult(sent=1)
    assert await queue.size() == 0
    assert len(mailer.messages) == 1
    assert mailer.messages[0].recipient == "bob@example.com"
    assert limiter.calls[0][0:2] == ("promo", "emails")
    assert limiter.calls[0][2] == RateLimitPolicy(capacity=2, refill_per_second=0.5)


async def test_worker_leaves_queue_untouched_when_rate_limited() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    await queue.enqueue(_email())
    mailer = FakeMailer()
    limiter = FakeLimiter(result=RateLimitResult(allowed=False, remaining=0, retry_after_seconds=4))
    worker = _worker(queue, mailer, limiter)

    result = await worker.run_once()

    assert result == PromoRunResult(retry_after_seconds=4)
    assert await queue.size() == 1
    assert mailer.messages == []


async def test_worker_dead_letters_malformed_json_and_continues() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    redis.lists.setdefault(promo_queue_key(), []).append("{bad")
    await queue.enqueue(_email())
    mailer = FakeMailer()
    worker = _worker(queue, mailer, FakeLimiter())

    result = await worker.run_once()

    assert result == PromoRunResult(sent=1, dead_lettered=1)
    assert await queue.failed_size() == 1
    assert len(mailer.messages) == 1
    assert await queue.size() == 0


async def test_worker_requeues_failed_delivery_with_attempt_count() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    await queue.enqueue(_email())
    mailer = FakeMailer(error=MailError("smtp down"))
    worker = _worker(queue, mailer, FakeLimiter(), max_attempts=3)

    first = await worker.run_once()

    assert first == PromoRunResult(failed=1, requeued=1)
    assert await queue.size() == 1
    raw = await queue.dequeue()
    assert raw is not None
    assert PromoEmail.from_payload(json.loads(raw)).attempts == 1

    mailer.error = None
    await queue.enqueue(PromoEmail.from_payload(json.loads(raw)))
    second = await worker.run_once()
    assert second.sent == 1
    assert len(mailer.messages) == 1


async def test_worker_dead_letters_after_max_attempts() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    await queue.enqueue(_email(attempts=2))
    mailer = FakeMailer(error=MailError("smtp down"))
    worker = _worker(queue, mailer, FakeLimiter(), max_attempts=3)

    result = await worker.run_once()

    assert result == PromoRunResult(failed=1, dead_lettered=1)
    assert await queue.size() == 0
    assert await queue.failed_size() == 1


async def test_worker_validates_configuration_and_stops_immediately() -> None:
    redis = FakeRedis()
    queue = PromoQueue(redis)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max attempts"):
        _worker(queue, FakeMailer(), FakeLimiter(), max_attempts=0)
    with pytest.raises(ValueError, match="interval"):
        _worker(queue, FakeMailer(), FakeLimiter(), interval_seconds=0)

    worker = _worker(queue, FakeMailer(), FakeLimiter(), interval_seconds=0.01)
    stop = asyncio.Event()
    stop.set()
    await worker.run_forever(stop)
    assert redis.lists == {}

    with pytest.raises(ValueError, match="max_messages"):
        await worker.run_once(max_messages=0)


def test_promo_parser_defaults_and_validation() -> None:
    parser = build_parser()
    args = parser.parse_args([])
    assert args.once is False
    assert args.interval == DEFAULT_PROMO_INTERVAL_SECONDS
    assert args.capacity == 10
    assert args.refill == 1.0
    assert args.max_attempts == 3
