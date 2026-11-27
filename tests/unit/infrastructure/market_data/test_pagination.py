"""Tests for deterministic half-open Binance kline pagination."""

from datetime import UTC, datetime, timedelta

import pytest

from app.domain.value_objects.time import CandleInterval
from app.infrastructure.market_data.binance.errors import BinancePayloadError
from app.infrastructure.market_data.binance.pagination import (
    BINANCE_MAX_KLINE_LIMIT,
    build_page_window,
    datetime_to_milliseconds,
    decode_cursor,
    encode_cursor,
    milliseconds_to_datetime,
)

START = datetime(2024, 1, 1, tzinfo=UTC)


def test_timestamp_conversion_and_cursor_round_trip_are_exact() -> None:
    milliseconds = datetime_to_milliseconds(START)

    assert milliseconds == 1_704_067_200_000
    assert milliseconds_to_datetime(milliseconds) == START
    assert decode_cursor(encode_cursor(milliseconds)) == milliseconds


def test_page_query_preserves_half_open_range_and_maximum_limit() -> None:
    end = START + timedelta(hours=1)
    window = build_page_window(
        start=START,
        end=end,
        interval=CandleInterval.FIFTEEN_MINUTES,
        cursor=None,
        limit=BINANCE_MAX_KLINE_LIMIT,
    )

    assert window.query_parameters["startTime"] == datetime_to_milliseconds(START)
    assert window.query_parameters["endTime"] == datetime_to_milliseconds(end) - 1
    assert window.query_parameters["timeZone"] == "0"


def test_full_page_advances_from_last_open_without_overlap() -> None:
    window = build_page_window(
        start=START,
        end=START + timedelta(hours=1),
        interval=CandleInterval.FIFTEEN_MINUTES,
        cursor=None,
        limit=2,
    )
    first = datetime_to_milliseconds(START)
    second = datetime_to_milliseconds(START + timedelta(minutes=15))

    cursor = window.next_cursor(returned_open_milliseconds=(first, second))

    assert cursor is not None
    assert decode_cursor(cursor) == datetime_to_milliseconds(START + timedelta(minutes=30))


@pytest.mark.parametrize(
    "opening_times",
    [
        (1_704_068_100_000, 1_704_067_200_000),
        (1_704_067_200_000, 1_704_067_200_000),
    ],
)
def test_invalid_source_page_order_is_rejected(opening_times: tuple[int, ...]) -> None:
    window = build_page_window(
        start=START,
        end=START + timedelta(hours=1),
        interval=CandleInterval.FIFTEEN_MINUTES,
        cursor=None,
        limit=2,
    )

    with pytest.raises(BinancePayloadError):
        window.next_cursor(returned_open_milliseconds=opening_times)


def test_invalid_range_and_out_of_range_cursor_are_rejected() -> None:
    with pytest.raises(ValueError, match="end must be after"):
        build_page_window(
            start=START,
            end=START,
            interval=CandleInterval.FIFTEEN_MINUTES,
            cursor=None,
            limit=1,
        )

    with pytest.raises(ValueError, match="outside"):
        build_page_window(
            start=START,
            end=START + timedelta(minutes=15),
            interval=CandleInterval.FIFTEEN_MINUTES,
            cursor=encode_cursor(datetime_to_milliseconds(START + timedelta(hours=1))),
            limit=1,
        )
