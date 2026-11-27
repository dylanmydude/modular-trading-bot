"""Recorded-fixture integration tests through the exchange-neutral provider port."""

import json
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.application.ports.market_data import MarketDataProvider
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import BTC_USDT, ETH_USDT, InstrumentId
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.market_data.binance.client import (
    BINANCE_PUBLIC_DATA_BASE_URL,
    BinanceMarketDataProvider,
    BinancePublicRestClient,
    adapter_has_no_secret_headers,
    assert_market_data_provider,
)

FIXTURES = Path(__file__).parents[3] / "fixtures" / "binance"
START = datetime(2024, 1, 1, tzinfo=UTC)


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@dataclass
class FixedClock:
    current: datetime

    def now(self) -> datetime:
        return self.current

    def advance_to(self, event_time: datetime) -> None:
        self.current = event_time


def _provider(
    clock: FixedClock,
    requests: list[httpx.Request],
) -> BinanceMarketDataProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        symbol = request.url.params["symbol"]
        if request.url.path == "/api/v3/exchangeInfo":
            fixture = f"{symbol.lower()}_exchange_info.json"
            return httpx.Response(200, request=request, json=_fixture(fixture))
        if request.url.path != "/api/v3/klines":
            return httpx.Response(404, request=request)

        rows = _fixture(f"{symbol.lower()}_klines_15m.json")
        assert isinstance(rows, list)
        start = int(request.url.params["startTime"])
        end = int(request.url.params["endTime"])
        limit = int(request.url.params["limit"])
        selected = [row for row in rows if start <= row[0] <= end][:limit]
        return httpx.Response(
            200,
            request=request,
            headers={"X-MBX-USED-WEIGHT-1M": "2"},
            json=selected,
        )

    http_client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url=BINANCE_PUBLIC_DATA_BASE_URL,
        timeout=1,
    )
    client = BinancePublicRestClient(http_client=http_client, sleeper=lambda _delay: None)
    return BinanceMarketDataProvider(
        client=client,
        clock=clock,
        historical_page_limit=2,
    )


@pytest.mark.parametrize(
    ("instrument", "expected_open"),
    [
        (BTC_USDT, Decimal("42000.10000000")),
        (ETH_USDT, Decimal("2280.10000000")),
    ],
)
def test_historical_pages_and_rules_map_for_both_instruments(
    instrument: InstrumentId,
    expected_open: Decimal,
) -> None:
    requests: list[httpx.Request] = []
    provider = _provider(FixedClock(START + timedelta(hours=1)), requests)

    page = provider.get_completed_candles(
        instrument,
        CandleInterval.FIFTEEN_MINUTES,
        START,
        START + timedelta(minutes=45),
    )
    rules = provider.get_instrument_rules(instrument)

    assert len(page.candles) == 2
    assert page.candles[0].open == expected_open
    assert page.candles[0].instrument == instrument
    assert page.next_cursor is not None
    assert rules.instrument == instrument
    assert rules.minimum_notional == Decimal("5.00000000")
    assert assert_market_data_provider(provider) is provider


def test_completed_operation_waits_for_close_confirmation() -> None:
    requests: list[httpx.Request] = []
    clock = FixedClock(START + timedelta(minutes=15) - timedelta(microseconds=1))
    provider = _provider(clock, requests)

    assert (
        provider.get_completed_candle_event(
            BTC_USDT,
            CandleInterval.FIFTEEN_MINUTES,
            START,
        )
        is None
    )

    clock.advance_to(START + timedelta(minutes=15))
    event = provider.get_completed_candle_event(
        BTC_USDT,
        CandleInterval.FIFTEEN_MINUTES,
        START,
    )
    assert type(event) is CompletedCandleEvent
    assert event.close == Decimal("42090.50000000")


def test_executable_open_operation_returns_only_open_boundary_shape() -> None:
    requests: list[httpx.Request] = []
    opening = START + timedelta(minutes=15)
    provider = _provider(FixedClock(opening), requests)

    event = provider.observe_executable_open(
        BTC_USDT,
        CandleInterval.FIFTEEN_MINUTES,
        opening,
    )

    assert type(event) is ExecutableOpenEvent
    assert event.executable_reference_open_price == Decimal("42090.50000000")
    assert {field.name for field in fields(event)} == {
        "instrument",
        "interval",
        "opening_timestamp",
        "executable_reference_open_price",
        "source_identity",
        "observation_timestamp",
    }
    for forbidden in ("high", "low", "close", "volume", "candle"):
        assert not hasattr(event, forbidden)


def test_adapter_emits_only_public_get_requests_without_credentials() -> None:
    requests: list[httpx.Request] = []
    provider: MarketDataProvider = _provider(
        FixedClock(START + timedelta(hours=1)),
        requests,
    )

    provider.get_completed_candles(
        BTC_USDT,
        CandleInterval.FIFTEEN_MINUTES,
        START,
        START + timedelta(minutes=15),
    )
    provider.get_instrument_rules(BTC_USDT)

    assert adapter_has_no_secret_headers()
    assert requests
    assert {request.method for request in requests} == {"GET"}
    assert {request.url.path for request in requests} <= {
        "/api/v3/klines",
        "/api/v3/exchangeInfo",
    }
    for request in requests:
        headers = {name.lower() for name in request.headers}
        assert "x-mbx-apikey" not in headers
        assert "authorization" not in headers
        assert "signature" not in request.url.params
