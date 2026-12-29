"""Rate-limited promotional email queue processor."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from redis.asyncio import Redis as AsyncRedis

from duco_server.config import get_admin_settings
from duco_server.domain.accounts import validate_username
from duco_server.gateway.ratelimit import RateLimiter, RateLimitPolicy
from duco_server.infra.mailer import Mailer, MailMessage
from duco_server.infra.redis import (
    create_redis_client,
    promo_failed_key,
    promo_queue_key,
)

logger = logging.getLogger(__name__)

DEFAULT_PROMO_INTERVAL_SECONDS: Final = 30.0
DEFAULT_PROMO_RATE_CAPACITY: Final = 10
DEFAULT_PROMO_RATE_REFILL_PER_SECOND: Final = 1.0
DEFAULT_PROMO_MAX_ATTEMPTS: Final = 3


@dataclass(frozen=True, slots=True)
class PromoEmail:
    """Rendered promotional email stored as JSON in the Redis queue."""

    recipient: str
    username: str
    subject: str
    html_body: str
    text_body: str | None = None
    attempts: int = 0

    def __post_init__(self) -> None:
        _validate_email(self.recipient, "recipient")
        validate_username(self.username)
        _validate_header(self.subject, "subject")
        if not self.html_body:
            raise ValueError("promo html_body must not be empty")
        if self.text_body is not None and not self.text_body:
            raise ValueError("promo text_body must not be empty when provided")
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int):
            raise ValueError("promo attempts must be an integer")
        if self.attempts < 0:
            raise ValueError("promo attempts must be non-negative")

    def to_payload(self) -> dict[str, object]:
        """Serialize to a JSON-compatible payload."""
        return {
            "recipient": self.recipient,
            "username": self.username,
            "subject": self.subject,
            "html_body": self.html_body,
            "text_body": self.text_body,
            "attempts": self.attempts,
        }

    @classmethod
    def from_payload(cls, payload: object) -> PromoEmail:
        """Validate a decoded JSON queue payload."""
        if not isinstance(payload, dict):
            raise ValueError("promo payload must be a JSON object")
        allowed = {
            "recipient",
            "username",
            "subject",
            "html_body",
            "text_body",
            "attempts",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise ValueError("promo payload has unknown fields")
        required = ("recipient", "username", "subject", "html_body")
        values: dict[str, object] = {}
        for key in required:
            value = payload.get(key)
            if not isinstance(value, str):
                raise ValueError(f"promo payload field {key} must be a string")
            values[key] = value
        text_body = payload.get("text_body")
        if text_body is not None and not isinstance(text_body, str):
            raise ValueError("promo payload field text_body must be a string or null")
        attempts = payload.get("attempts", 0)
        if isinstance(attempts, bool) or not isinstance(attempts, int):
            raise ValueError("promo payload field attempts must be an integer")
        return cls(
            recipient=str(values["recipient"]),
            username=str(values["username"]),
            subject=str(values["subject"]),
            html_body=str(values["html_body"]),
            text_body=text_body,
            attempts=attempts,
        )

    def next_attempt(self) -> PromoEmail:
        """Return a copy with the delivery attempt counter incremented."""
        return replace(self, attempts=self.attempts + 1)


class PromoQueue:
    """Redis-list backed FIFO queue with a dead-letter list."""

    def __init__(self, redis: AsyncRedis) -> None:
        self._redis = redis

    async def enqueue(self, email: PromoEmail) -> int:
        """Append an email to the queue and return the new queue length."""
        return int(await self._redis.rpush(promo_queue_key(), _serialize(email)))

    async def dequeue(self) -> str | None:
        """Pop the oldest raw JSON payload, or None when the queue is empty."""
        raw = await self._redis.lpop(promo_queue_key())
        if raw is None:
            return None
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return str(raw)

    async def requeue(self, email: PromoEmail) -> int:
        """Append a retry payload to the tail of the queue."""
        return int(await self._redis.rpush(promo_queue_key(), _serialize(email)))

    async def dead_letter(self, raw: str, reason: str) -> int:
        """Append a failed/malformed payload to the dead-letter list."""
        payload = json.dumps(
            {"raw": raw, "reason": reason},
            sort_keys=True,
            separators=(",", ":"),
        )
        return int(await self._redis.rpush(promo_failed_key(), payload))

    async def size(self) -> int:
        """Return the number of pending queue entries."""
        return int(await self._redis.llen(promo_queue_key()))

    async def failed_size(self) -> int:
        """Return the number of dead-lettered payloads."""
        return int(await self._redis.llen(promo_failed_key()))


def _serialize(email: PromoEmail) -> str:
    return json.dumps(
        email.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )


@dataclass(frozen=True, slots=True)
class PromoRunResult:
    """Counts from one processing cycle."""

    sent: int = 0
    failed: int = 0
    requeued: int = 0
    dead_lettered: int = 0
    retry_after_seconds: int = 0


@dataclass(frozen=True, slots=True)
class PromoWorker:
    """Drain the promotional email queue under a Redis token-bucket limit."""

    queue: PromoQueue
    mailer: Mailer
    rate_limiter: RateLimiter
    policy: RateLimitPolicy = field(
        default_factory=lambda: RateLimitPolicy(
            capacity=DEFAULT_PROMO_RATE_CAPACITY,
            refill_per_second=DEFAULT_PROMO_RATE_REFILL_PER_SECOND,
        )
    )
    max_attempts: int = DEFAULT_PROMO_MAX_ATTEMPTS
    interval_seconds: float = DEFAULT_PROMO_INTERVAL_SECONDS

    def __post_init__(self) -> None:
        if self.max_attempts <= 0:
            raise ValueError("promo max attempts must be positive")
        if self.interval_seconds <= 0:
            raise ValueError("promo interval must be positive")

    async def process_one(self) -> PromoRunResult:
        """Attempt to send the oldest queued promotional email."""
        if await self.queue.size() == 0:
            return PromoRunResult()
        limit = await self.rate_limiter.check(
            "promo",
            "emails",
            policy=self.policy,
        )
        if not limit.allowed:
            return PromoRunResult(retry_after_seconds=limit.retry_after_seconds)
        raw = await self.queue.dequeue()
        if raw is None:
            return PromoRunResult()
        try:
            email = PromoEmail.from_payload(json.loads(raw))
        except (json.JSONDecodeError, ValueError) as exc:
            await self.queue.dead_letter(raw, str(exc))
            logger.warning("dead-lettered malformed promo email: %s", exc)
            return PromoRunResult(dead_lettered=1)
        try:
            await asyncio.to_thread(
                self.mailer.send,
                MailMessage(
                    recipient=email.recipient,
                    subject=email.subject,
                    html_body=email.html_body,
                    text_body=email.text_body,
                ),
            )
        except Exception as exc:
            failed_email = email.next_attempt()
            if failed_email.attempts >= self.max_attempts:
                await self.queue.dead_letter(raw, str(exc))
                logger.warning(
                    "dead-lettered promo email to %s after %d attempts: %s",
                    email.recipient,
                    failed_email.attempts,
                    exc,
                )
                return PromoRunResult(failed=1, dead_lettered=1)
            await self.queue.requeue(failed_email)
            logger.warning(
                "promo email to %s failed (attempt %d/%d): %s",
                email.recipient,
                failed_email.attempts,
                self.max_attempts,
                exc,
            )
            return PromoRunResult(failed=1, requeued=1)
        return PromoRunResult(sent=1)

    async def run_once(self, *, max_messages: int | None = None) -> PromoRunResult:
        """Process queued emails until empty, rate-limited, or a transient failure."""
        if max_messages is not None and max_messages <= 0:
            raise ValueError("max_messages must be positive")
        sent = 0
        failed = 0
        requeued = 0
        dead_lettered = 0
        retry_after = 0
        processed = 0
        while max_messages is None or processed < max_messages:
            step = await self.process_one()
            sent += step.sent
            failed += step.failed
            requeued += step.requeued
            dead_lettered += step.dead_lettered
            if step.retry_after_seconds > 0:
                retry_after = step.retry_after_seconds
                break
            if step.sent == 0 and step.failed == 0 and step.dead_lettered == 0:
                break
            processed += 1
            if step.requeued > 0:
                break
        return PromoRunResult(
            sent=sent,
            failed=failed,
            requeued=requeued,
            dead_lettered=dead_lettered,
            retry_after_seconds=retry_after,
        )

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Drain the queue periodically until the stop event is set."""
        stop = stop_event or asyncio.Event()
        while not stop.is_set():
            delay = self.interval_seconds
            try:
                result = await self.run_once()
            except Exception:
                logger.exception("promo worker cycle failed")
            else:
                if result.retry_after_seconds > 0:
                    delay = float(result.retry_after_seconds)
                if result.sent or result.failed or result.dead_lettered:
                    logger.info(
                        "promo cycle: sent=%d failed=%d requeued=%d dead=%d",
                        result.sent,
                        result.failed,
                        result.requeued,
                        result.dead_lettered,
                    )
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                continue


def _validate_email(value: str, name: str) -> None:
    _validate_header(value, name)
    if "@" not in value or value.startswith("@") or value.endswith("@"):
        raise ValueError(f"promo {name} must be an email address")


def _validate_header(value: str, name: str) -> None:
    if (
        not value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or "\r" in value
        or "\n" in value
    ):
        raise ValueError(f"promo {name} must be a non-empty single line")


def build_parser() -> argparse.ArgumentParser:
    """Build the promotional email worker parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.promo",
        description="Process the rate-limited promotional email queue.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="drain available emails once and exit",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_PROMO_INTERVAL_SECONDS,
        help="seconds between drain cycles in continuous mode",
    )
    parser.add_argument(
        "--capacity",
        type=int,
        default=DEFAULT_PROMO_RATE_CAPACITY,
        help="token-bucket burst capacity",
    )
    parser.add_argument(
        "--refill",
        type=float,
        default=DEFAULT_PROMO_RATE_REFILL_PER_SECOND,
        help="tokens refilled per second",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_PROMO_MAX_ATTEMPTS,
        help="delivery attempts before dead-lettering",
    )
    return parser


async def run_promo_worker(args: argparse.Namespace) -> int:
    """Connect to Redis/SMTP and drain or continuously process the promo queue."""
    settings = get_admin_settings()
    redis = create_redis_client(settings.redis_url)
    try:
        worker = PromoWorker(
            queue=PromoQueue(redis),
            mailer=Mailer.from_environment(),
            rate_limiter=RateLimiter(redis),
            policy=RateLimitPolicy(
                capacity=args.capacity,
                refill_per_second=args.refill,
            ),
            max_attempts=args.max_attempts,
            interval_seconds=args.interval,
        )
        if args.once:
            result = await worker.run_once()
            logger.info(
                "promo run: sent=%d failed=%d requeued=%d dead=%d",
                result.sent,
                result.failed,
                result.requeued,
                result.dead_lettered,
            )
            return 0 if result.failed == 0 and result.dead_lettered == 0 else 1
        await worker.run_forever()
        return 0
    finally:
        await redis.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the promo worker."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    if args.capacity <= 0:
        parser.error("--capacity must be positive")
    if args.refill <= 0:
        parser.error("--refill must be positive")
    if args.max_attempts <= 0:
        parser.error("--max-attempts must be positive")
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(run_promo_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
