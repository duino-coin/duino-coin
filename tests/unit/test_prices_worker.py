"""Tests for the periodic DUCO price worker."""

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from duco_server.workers.prices import (
    COINGECKO_URL,
    DUCO_RATES_URL,
    MAGI_STATS_URL,
    TRONSCAN_ACCOUNT_URL,
    DucoPriceFetcher,
    PriceFetchError,
    PriceWorker,
    build_parser,
)

RATES_PAYLOAD: dict[str, Any] = {
    "result": {
        "xmg": {"sell": 0.5},
        "bch": {"sell": 2},
        "trx": {"sell": 3},
        "nano": {"sell": 4},
    }
}
COINGECKO_PAYLOAD: dict[str, Any] = {
    "bitcoin-cash": {"usd": 100},
    "tron": {"usd": 0.2},
    "nano": {"usd": 1.0},
}
MAGI_PAYLOAD: dict[str, Any] = {
    "result": {
        "price": {
            "btcpop": 0.01,
            "ducoexchange": 0.02,
            "fluffyswap": 0.015,
        }
    }
}
TRONSCAN_PAYLOAD: dict[str, Any] = {
    "tokens": [
        {"tokenId": "_", "balance": "200000"},
        {"tokenId": "other", "balance": "999"},
        {"tokenId": "TWYaXdxA12JywrUdou3PFD1fvx2PWjqK9U", "balance": "100000"},
    ]
}


def _transport(
    *,
    rates: dict[str, Any] | None = None,
    coingecko: dict[str, Any] | None = None,
    magi: dict[str, Any] | None = None,
    tron: dict[str, Any] | None = None,
    status_overrides: Mapping[str, int] | None = None,
    seen_headers: list[httpx.Headers] | None = None,
) -> httpx.MockTransport:
    payloads = {
        DUCO_RATES_URL: RATES_PAYLOAD if rates is None else rates,
        COINGECKO_URL: COINGECKO_PAYLOAD if coingecko is None else coingecko,
        MAGI_STATS_URL: MAGI_PAYLOAD if magi is None else magi,
        TRONSCAN_ACCOUNT_URL: TRONSCAN_PAYLOAD if tron is None else tron,
    }
    statuses = dict(status_overrides or {})

    def handler(request: httpx.Request) -> httpx.Response:
        if seen_headers is not None:
            seen_headers.append(request.headers)
        url = str(request.url)
        status = statuses.get(url, 200)
        if status != 200:
            return httpx.Response(status, json={"error": "failed"})
        return httpx.Response(status, json=payloads[url])

    return httpx.MockTransport(handler)


async def _fetch(
    *,
    transport: httpx.MockTransport | None = None,
    tronscan_api_key: str | None = None,
    chain_prices_path: Path | None = None,
) -> dict[str, Decimal]:
    async with httpx.AsyncClient(
        transport=transport or _transport(),
        timeout=1.0,
    ) as client:
        fetcher = DucoPriceFetcher(
            client,
            tronscan_api_key=tronscan_api_key,
            chain_prices_path=chain_prices_path,
        )
        return await fetcher.fetch()


async def test_fetch_computes_core_optional_and_max_prices() -> None:
    headers: list[httpx.Headers] = []
    prices = await _fetch(
        transport=_transport(seen_headers=headers),
        tronscan_api_key="tron-key",
    )

    assert prices == {
        "bch": Decimal("200"),
        "trx": Decimal("0.6"),
        "nano": Decimal("4"),
        "xmg": Decimal("0.01"),
        "sunswap": Decimal("0.4"),
        "max": Decimal("200"),
    }
    assert any(header.get("TRON-PRO-API-KEY") == "tron-key" for header in headers)


async def test_fetch_loads_optional_chain_prices_file(tmp_path: Path) -> None:
    chain_file = tmp_path / "chain_prices.json"
    chain_file.write_text(
        json.dumps({"bsc": 0.1, "matic": 0.2, "celo": 0.3}),
        encoding="utf-8",
    )

    prices = await _fetch(chain_prices_path=chain_file)

    assert prices["pancake"] == Decimal("0.1")
    assert prices["sushi"] == Decimal("0.2")
    assert prices["ubeswap"] == Decimal("0.3")
    assert prices["max"] == Decimal("200")


async def test_fetch_skips_failures_in_optional_sources(tmp_path: Path) -> None:
    transport = _transport(
        status_overrides={
            MAGI_STATS_URL: 500,
            TRONSCAN_ACCOUNT_URL: 500,
        }
    )
    missing_chain = tmp_path / "missing.json"

    prices = await _fetch(transport=transport, chain_prices_path=missing_chain)

    assert "xmg" not in prices
    assert "sunswap" not in prices
    assert prices["bch"] == Decimal("200")
    assert prices["max"] == Decimal("200")


async def test_fetch_rejects_malformed_optional_payloads() -> None:
    transport = _transport(
        magi={"result": {"price": {"btcpop": "bad"}}},
        tron={"tokens": [{"tokenId": "_", "balance": "0"}]},
    )

    prices = await _fetch(transport=transport)

    assert "xmg" not in prices
    assert "sunswap" not in prices


@pytest.mark.parametrize(
    "transport",
    [
        _transport(status_overrides={DUCO_RATES_URL: 500}),
        _transport(coingecko={"bitcoin-cash": {"usd": 100}}),
    ],
)
async def test_fetch_fails_when_required_source_is_unusable(
    transport: httpx.MockTransport,
) -> None:
    with pytest.raises((httpx.HTTPStatusError, PriceFetchError)):
        await _fetch(transport=transport)


async def test_fetch_rejects_invalid_chain_prices_file(tmp_path: Path) -> None:
    chain_file = tmp_path / "chain_prices.json"
    chain_file.write_text("[]", encoding="utf-8")
    prices = await _fetch(chain_prices_path=chain_file)
    assert "pancake" not in prices


class FakeFetcher:
    """Price fetcher fake yielding configured prices or errors."""

    def __init__(
        self,
        prices: dict[str, Decimal] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.prices = prices or {}
        self.error = error
        self.calls = 0

    async def fetch(self) -> dict[str, Decimal]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.prices


class FakePriceRepository:
    """Price repository fake recording upsert arguments."""

    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, Decimal], date, int]] = []

    async def upsert_prices(
        self,
        prices: Mapping[str, Decimal],
        *,
        day: date,
        day_unix: int,
    ) -> None:
        self.calls.append((dict(prices), day, day_unix))


def _worker(
    fetcher: FakeFetcher,
    repository: FakePriceRepository,
    *,
    interval: float = 300.0,
) -> PriceWorker:
    return PriceWorker(
        repository=repository,  # type: ignore[arg-type]
        fetcher=fetcher,  # type: ignore[arg-type]
        interval_seconds=interval,
        clock=lambda: datetime(2026, 12, 28, 15, 30, tzinfo=UTC),
    )


async def test_price_worker_run_once_upserts_with_utc_day() -> None:
    fetcher = FakeFetcher({"xmg": Decimal("0.01")})
    repository = FakePriceRepository()
    worker = _worker(fetcher, repository)

    written = await worker.run_once()

    assert written is True
    expected_unix = int(datetime(2026, 12, 28, tzinfo=UTC).timestamp())
    assert repository.calls == [({"xmg": Decimal("0.01")}, date(2026, 12, 28), expected_unix)]


async def test_price_worker_skips_write_when_fetch_fails_or_is_empty() -> None:
    failing_repo = FakePriceRepository()
    failing = _worker(
        FakeFetcher(error=RuntimeError("network down")),
        failing_repo,
    )
    assert await failing.run_once() is False
    assert failing_repo.calls == []

    empty_repo = FakePriceRepository()
    empty = _worker(FakeFetcher({}), empty_repo)
    assert await empty.run_once() is False
    assert empty_repo.calls == []


async def test_price_worker_validates_interval_and_stops_immediately() -> None:
    with pytest.raises(ValueError, match="interval"):
        _worker(FakeFetcher(), FakePriceRepository(), interval=0)

    fetcher = FakeFetcher({"xmg": Decimal("0.01")})
    repository = FakePriceRepository()
    worker = _worker(fetcher, repository, interval=0.01)
    stop = asyncio.Event()
    stop.set()

    await worker.run_forever(stop)
    assert fetcher.calls == 0
    assert repository.calls == []


def test_price_worker_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.once is False
    assert args.interval == 300.0
    assert args.chain_prices is None
