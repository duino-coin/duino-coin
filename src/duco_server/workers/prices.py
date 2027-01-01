"""Periodic price fetcher and price_history writer."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import time as dt_time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

import httpx
from pydantic import BaseModel, Field

from duco_server.config import get_admin_settings
from duco_server.infra.db import Database
from duco_server.infra.repos.prices import PriceRepository

logger = logging.getLogger(__name__)

DEFAULT_PRICE_INTERVAL_SECONDS: Final = 5 * 60.0
DEFAULT_HTTP_TIMEOUT_SECONDS: Final = 15.0
PRICE_SCALE: Final = Decimal("0.00000001")
DUCO_RATES_URL: Final = "https://github.com/duino-coin/duco-exchange/raw/master/api/v1/rates"
COINGECKO_URL: Final = (
    "https://api.coingecko.com/api/v3/simple/price"
    "?ids=tron,bitcoin-cash,ripple,digibyte,nano,fujicoin,bitcoin,ravencoin"
    "&vs_currencies=usd"
)
MAGI_STATS_URL: Final = "https://magi.duinocoin.com/statistics"
TRONSCAN_ACCOUNT_URL: Final = (
    "https://apilist.tronscan.org/api/account?address=TRAoFeB7n8Tt4nZGTRB8La4UP4i84bsoMh"
)
TRONSCAN_WDUCO_CONTRACT: Final = "TWYaXdxA12JywrUdou3PFD1fvx2PWjqK9U"
TRON_BALANCE_DIVISOR: Final = Decimal("100000")
MAX_PRICE_THRESHOLD: Final = Decimal("0.001")
MAX_PRICE_RESPONSE_BYTES: Final = 1024 * 1024

_CHAIN_ASSET_MAP: Final = {
    "bsc": "pancake",
    "matic": "sushi",
    "celo": "ubeswap",
}


class PriceFetchError(RuntimeError):
    """A required external price source returned unusable data."""


class _RateEntry(BaseModel):
    sell: float


class _ExchangeRates(BaseModel):
    xmg: _RateEntry
    bch: _RateEntry
    trx: _RateEntry
    nano: _RateEntry


class _ExchangeRatesResponse(BaseModel):
    result: _ExchangeRates


class _UsdEntry(BaseModel):
    usd: float


class _CoinGeckoPrices(BaseModel):
    bitcoin_cash: _UsdEntry = Field(alias="bitcoin-cash")
    tron: _UsdEntry
    nano: _UsdEntry


@dataclass(frozen=True, slots=True)
class PriceWorker:
    """Fetch DUCO exchange prices and upsert them into PostgreSQL."""

    repository: PriceRepository
    fetcher: DucoPriceFetcher
    interval_seconds: float = DEFAULT_PRICE_INTERVAL_SECONDS
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0:
            raise ValueError("price interval must be positive")

    async def run_once(self) -> bool:
        """Fetch and persist one day's prices; return whether a write happened."""
        try:
            prices = await self.fetcher.fetch()
        except Exception:
            logger.exception("failed to fetch DUCO prices")
            return False
        if not prices:
            logger.warning("price fetch produced no usable prices")
            return False

        now = self.clock()
        day = now.astimezone(UTC).date()
        day_unix = int(datetime.combine(day, dt_time.min, tzinfo=UTC).timestamp())
        await self.repository.upsert_prices(
            prices,
            day=day,
            day_unix=day_unix,
        )
        logger.info("stored %d DUCO prices for %s", len(prices), day)
        return True

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run fetch cycles until the stop event is set."""
        stop = stop_event or asyncio.Event()
        while not stop.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                continue


class DucoPriceFetcher:
    """Fetch and compute DUCO prices from the legacy public APIs."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        tronscan_api_key: str | None = None,
        chain_prices_path: Path | None = None,
    ) -> None:
        self._client = client
        self._tronscan_api_key = tronscan_api_key
        self._chain_prices_path = chain_prices_path

    async def fetch(self) -> dict[str, Decimal]:
        """Fetch rates and market prices and return asset -> DUCO price."""
        rates_raw, coingecko_raw = await asyncio.gather(
            self._get_required_json(DUCO_RATES_URL),
            self._get_required_json(COINGECKO_URL),
        )
        try:
            rates = _ExchangeRatesResponse.model_validate(rates_raw).result
            coingecko = _CoinGeckoPrices.model_validate(coingecko_raw)
        except ValueError as exc:
            raise PriceFetchError("invalid price source payload") from exc

        trx_usd = _positive_decimal(coingecko.tron.usd, "tron")
        nano_usd = _positive_decimal(coingecko.nano.usd, "nano")
        bch_usd = _positive_decimal(coingecko.bitcoin_cash.usd, "bitcoin-cash")

        prices: dict[str, Decimal] = {
            "bch": _round_price(bch_usd * _positive_decimal(rates.bch.sell, "bch rate")),
            "trx": _round_price(trx_usd * _positive_decimal(rates.trx.sell, "trx rate")),
            "nano": _round_price(nano_usd * _positive_decimal(rates.nano.sell, "nano rate")),
        }

        tron_headers: dict[str, str] | None = None
        if self._tronscan_api_key:
            tron_headers = {"TRON-PRO-API-KEY": self._tronscan_api_key}
        magi_raw, tron_raw = await asyncio.gather(
            self._get_optional_json(MAGI_STATS_URL),
            self._get_optional_json(TRONSCAN_ACCOUNT_URL, headers=tron_headers),
        )

        xmg_usd = _extract_xmg_usd(magi_raw)
        if xmg_usd is not None:
            prices["xmg"] = _round_price(xmg_usd * _positive_decimal(rates.xmg.sell, "xmg rate"))

        sunswap = _extract_sunswap_price(tron_raw, trx_usd)
        if sunswap is not None:
            prices["sunswap"] = sunswap

        prices.update(self._load_chain_prices())

        if prices:
            max_price = max(prices.values())
            if max_price > MAX_PRICE_THRESHOLD:
                prices["max"] = _round_price(max_price)
        return prices

    async def _get_required_json(self, url: str) -> object:
        payload = await self._read_bounded(url, None)
        try:
            return json.loads(payload)
        except ValueError as exc:
            raise PriceFetchError(f"non-JSON response from {url}") from exc

    async def _get_optional_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> object | None:
        try:
            payload = await self._read_bounded(url, headers)
            parsed: object = json.loads(payload)
            return parsed
        except (httpx.HTTPError, ValueError, PriceFetchError) as exc:
            logger.warning("optional price source failed: %s: %s", url, exc)
            return None

    async def _read_bounded(
        self,
        url: str,
        headers: dict[str, str] | None,
    ) -> bytes:
        payload = bytearray()
        async with self._client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(payload) + len(chunk) > MAX_PRICE_RESPONSE_BYTES:
                    raise PriceFetchError(f"price response too large from {url}")
                payload.extend(chunk)
        return bytes(payload)

    def _load_chain_prices(self) -> dict[str, Decimal]:
        if self._chain_prices_path is None:
            return {}
        try:
            raw = json.loads(self._chain_prices_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("failed to read chain prices: %s", exc)
            return {}
        if not isinstance(raw, dict):
            logger.warning("chain prices file is not a JSON object")
            return {}
        prices: dict[str, Decimal] = {}
        for source_key, asset in _CHAIN_ASSET_MAP.items():
            if source_key not in raw:
                continue
            try:
                value = _non_negative_decimal(raw[source_key], source_key)
            except PriceFetchError:
                logger.warning("invalid chain price for %s", source_key)
                continue
            prices[asset] = _round_price(value)
        return prices


def _extract_xmg_usd(raw: object | None) -> Decimal | None:
    if not isinstance(raw, dict):
        return None
    result = raw.get("result")
    if not isinstance(result, dict):
        return None
    price = result.get("price")
    if not isinstance(price, dict):
        return None
    values: list[Decimal] = []
    for key in ("btcpop", "ducoexchange", "fluffyswap"):
        if key not in price:
            continue
        try:
            values.append(_non_negative_decimal(price[key], key))
        except PriceFetchError:
            continue
    if not values:
        return None
    return max(values)


def _extract_sunswap_price(raw: object | None, trx_usd: Decimal) -> Decimal | None:
    if not isinstance(raw, dict):
        return None
    tokens = raw.get("tokens")
    if not isinstance(tokens, list):
        return None
    balances: dict[str, Decimal] = {}
    for token in tokens:
        if not isinstance(token, dict):
            continue
        token_id = token.get("tokenId")
        if token_id not in ("_", TRONSCAN_WDUCO_CONTRACT):
            continue
        if "balance" not in token:
            continue
        try:
            balances[str(token_id)] = _non_negative_decimal(
                token["balance"],
                str(token_id),
            )
        except PriceFetchError:
            return None
    trx_balance = balances.get("_")
    wduco_balance = balances.get(TRONSCAN_WDUCO_CONTRACT)
    if trx_balance is None or wduco_balance is None:
        return None
    trx_amount = trx_balance / TRON_BALANCE_DIVISOR
    wduco_amount = wduco_balance / TRON_BALANCE_DIVISOR
    if trx_amount <= 0 or wduco_amount <= 0:
        return None
    return _round_price((trx_amount / wduco_amount) * trx_usd)


def _positive_decimal(value: float, name: str) -> Decimal:
    decimal_value = _decimal_from_number(value, name)
    if decimal_value <= 0:
        raise PriceFetchError(f"{name} must be positive")
    return decimal_value


def _non_negative_decimal(value: object, name: str) -> Decimal:
    return _decimal_from_number(value, name)


def _decimal_from_number(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise PriceFetchError(f"{name} is not numeric")
    if isinstance(value, float) and not math.isfinite(value):
        raise PriceFetchError(f"{name} is not finite")
    try:
        decimal_value = Decimal(str(value))
    except InvalidOperation as exc:
        raise PriceFetchError(f"{name} is not numeric") from exc
    if not decimal_value.is_finite() or decimal_value < 0:
        raise PriceFetchError(f"{name} must be finite and non-negative")
    return decimal_value


def _round_price(value: Decimal) -> Decimal:
    return round(value, 8)


def build_parser() -> argparse.ArgumentParser:
    """Build the price worker argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m duco_server.workers.prices",
        description="Fetch DUCO prices and write them to PostgreSQL price_history.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run a single fetch cycle and exit",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_PRICE_INTERVAL_SECONDS,
        help="seconds between fetch cycles in continuous mode",
    )
    parser.add_argument(
        "--chain-prices",
        type=Path,
        default=None,
        help="optional legacy chain_prices.json with bsc/matic/celo keys",
    )
    return parser


async def run_price_worker(args: argparse.Namespace) -> int:
    """Connect to PostgreSQL and run one cycle or the continuous loop."""
    settings = get_admin_settings()
    database = await Database.connect(settings.database_url)
    try:
        timeout = httpx.Timeout(DEFAULT_HTTP_TIMEOUT_SECONDS)
        tronscan_key = (
            settings.tronscan_api_key.get_secret_value()
            if settings.tronscan_api_key is not None
            else None
        )
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            fetcher = DucoPriceFetcher(
                client,
                tronscan_api_key=tronscan_key or None,
                chain_prices_path=args.chain_prices,
            )
            worker = PriceWorker(
                repository=PriceRepository(database),
                fetcher=fetcher,
                interval_seconds=args.interval,
            )
            if args.once:
                return 0 if await worker.run_once() else 1
            await worker.run_forever()
            return 0
    finally:
        await database.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the price worker."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    logging.basicConfig(level=logging.INFO)
    return asyncio.run(run_price_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
