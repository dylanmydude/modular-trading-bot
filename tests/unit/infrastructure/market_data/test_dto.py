"""Strict validation tests for Binance public response DTOs."""

import json
from pathlib import Path

import pytest

from app.infrastructure.market_data.binance.dto import (
    parse_exchange_info_payload,
    parse_kline_payload,
)
from app.infrastructure.market_data.binance.errors import BinancePayloadError

FIXTURES = Path(__file__).parents[3] / "fixtures" / "binance"


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_valid_kline_keeps_decimal_source_values_as_strings() -> None:
    rows = parse_kline_payload(_fixture("btcusdt_klines_15m.json"))

    assert len(rows) == 2
    assert rows[0].open_time_milliseconds == 1_704_067_200_000
    assert rows[0].open_price == "42000.10000000"
    assert type(rows[0].open_price) is str


def test_malformed_kline_is_rejected_without_coercion() -> None:
    with pytest.raises(BinancePayloadError, match="invalid row"):
        parse_kline_payload(_fixture("malformed_kline.json"))


def test_exchange_info_requires_integer_source_timestamp() -> None:
    payload = _fixture("btcusdt_exchange_info.json")
    assert isinstance(payload, dict)
    payload["serverTime"] = "1704069000000"

    with pytest.raises(BinancePayloadError, match="exchange-info"):
        parse_exchange_info_payload(payload)
