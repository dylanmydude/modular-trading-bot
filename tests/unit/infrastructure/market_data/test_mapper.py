"""Mapping tests for exchange-neutral Binance adapter boundaries."""

import json
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import BTC_USDT, ETH_USDT, InstrumentId
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.market_data.binance.dto import (
    parse_exchange_info_payload,
    parse_kline_payload,
)
from app.infrastructure.market_data.binance.errors import BinanceIncompleteCandleError
from app.infrastructure.market_data.binance.mapper import (
    map_completed_candle,
    map_executable_open_event,
    map_instrument_rules,
)

FIXTURES = Path(__file__).parents[3] / "fixtures" / "binance"
OPEN_TIME = datetime(2024, 1, 1, tzinfo=UTC)
CLOSE_TIME = OPEN_TIME + timedelta(minutes=15)


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_completed_candle_maps_decimal_values_timestamps_and_identity() -> None:
    kline = parse_kline_payload(_fixture("btcusdt_klines_15m.json"))[0]

    candle = map_completed_candle(
        kline=kline,
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        observation_timestamp=CLOSE_TIME,
    )

    assert candle.open_timestamp == OPEN_TIME
    assert candle.close_timestamp == CLOSE_TIME
    assert candle.open == Decimal("42000.10000000")
    assert candle.volume == Decimal("12.34567800")
    assert type(candle.open) is Decimal
    assert candle.source_identity == "BINANCE:BTCUSDT:15m:1704067200000"


def test_completed_candle_cannot_map_before_close_boundary() -> None:
    kline = parse_kline_payload(_fixture("btcusdt_klines_15m.json"))[0]

    with pytest.raises(BinanceIncompleteCandleError):
        map_completed_candle(
            kline=kline,
            instrument=BTC_USDT,
            interval=CandleInterval.FIFTEEN_MINUTES,
            observation_timestamp=CLOSE_TIME - timedelta(microseconds=1),
        )


def test_executable_open_projection_exposes_exactly_six_permitted_fields() -> None:
    kline = parse_kline_payload(_fixture("btcusdt_klines_15m.json"))[1]

    event = map_executable_open_event(
        kline=kline,
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        observation_timestamp=CLOSE_TIME,
    )

    assert type(event) is ExecutableOpenEvent
    assert event.opening_timestamp == CLOSE_TIME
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


@pytest.mark.parametrize(
    ("instrument", "fixture_name", "minimum_quantity", "quantity_step"),
    [
        (BTC_USDT, "btcusdt_exchange_info.json", "0.00001000", "0.00001000"),
        (ETH_USDT, "ethusdt_exchange_info.json", "0.00010000", "0.00010000"),
    ],
)
def test_public_symbol_rules_map_for_fixed_instruments(
    instrument: InstrumentId,
    fixture_name: str,
    minimum_quantity: str,
    quantity_step: str,
) -> None:
    rules = map_instrument_rules(
        exchange_info=parse_exchange_info_payload(_fixture(fixture_name)),
        instrument=instrument,
        observation_timestamp=datetime(2024, 1, 1, 0, 31, tzinfo=UTC),
    )

    assert rules.instrument == instrument
    assert rules.minimum_quantity == Decimal(minimum_quantity)
    assert rules.quantity_step == Decimal(quantity_step)
    assert rules.price_tick == Decimal("0.01000000")
    assert rules.minimum_notional == Decimal("5.00000000")
    assert rules.effective_from == datetime(2024, 1, 1, 0, 30, tzinfo=UTC)
