"""Transport and failure tests for the public Binance REST client."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.domain.value_objects.time import CandleInterval
from app.infrastructure.market_data.binance.client import (
    BINANCE_PUBLIC_DATA_BASE_URL,
    BinancePublicRestClient,
)
from app.infrastructure.market_data.binance.errors import (
    BinanceHttpError,
    BinancePayloadError,
    BinanceRateLimitError,
    BinanceTimeoutError,
    FailureCategory,
)
from app.infrastructure.market_data.binance.pagination import KlinePageWindow
from app.infrastructure.market_data.binance.rate_limits import RetryPolicy

FIXTURES = Path(__file__).parents[3] / "fixtures" / "binance"
WINDOW = KlinePageWindow(
    start_milliseconds=1_704_067_200_000,
    end_exclusive_milliseconds=1_704_068_100_000,
    limit=1,
    interval=CandleInterval.FIFTEEN_MINUTES,
)


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _client(
    handler: httpx.MockTransport,
    delays: list[timedelta],
    *,
    maximum_delay: timedelta = timedelta(seconds=15),
) -> BinancePublicRestClient:
    http_client = httpx.Client(
        transport=handler,
        base_url=BINANCE_PUBLIC_DATA_BASE_URL,
        timeout=1,
    )
    return BinancePublicRestClient(
        http_client=http_client,
        retry_policy=RetryPolicy(maximum_attempts=3, maximum_delay=maximum_delay),
        sleeper=delays.append,
    )


def test_timeout_retries_are_bounded_then_succeed() -> None:
    calls = 0
    delays: list[timedelta] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ReadTimeout("test timeout", request=request)
        return httpx.Response(200, request=request, json=_fixture("btcusdt_klines_15m.json"))

    client = _client(httpx.MockTransport(handler), delays)

    result = client.get_klines(source_symbol="BTCUSDT", window=WINDOW)

    assert len(result.value) == 2
    assert calls == 3
    assert delays == [timedelta(milliseconds=250), timedelta(milliseconds=500)]


def test_timeout_exhaustion_has_stable_classification() -> None:
    calls = 0
    delays: list[timedelta] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("test timeout", request=request)

    client = _client(httpx.MockTransport(handler), delays)

    with pytest.raises(BinanceTimeoutError) as caught:
        client.get_klines(source_symbol="BTCUSDT", window=WINDOW)

    assert caught.value.category is FailureCategory.TIMEOUT
    assert calls == 3
    assert len(delays) == 2


def test_rate_limit_honours_retry_after_then_succeeds() -> None:
    calls = 0
    delays: list[timedelta] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                request=request,
                headers={"Retry-After": "2", "X-MBX-USED-WEIGHT-1M": "100"},
                json=_fixture("rate_limit_error.json"),
            )
        return httpx.Response(200, request=request, json=_fixture("btcusdt_klines_15m.json"))

    client = _client(httpx.MockTransport(handler), delays)

    client.get_klines(source_symbol="BTCUSDT", window=WINDOW)

    assert calls == 2
    assert delays == [timedelta(seconds=2)]


def test_excessive_retry_after_fails_without_sleeping() -> None:
    delays: list[timedelta] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            request=request,
            headers={"Retry-After": "16"},
            json=_fixture("rate_limit_error.json"),
        )

    client = _client(httpx.MockTransport(handler), delays)

    with pytest.raises(BinanceRateLimitError):
        client.get_klines(source_symbol="BTCUSDT", window=WINDOW)

    assert delays == []


def test_non_retryable_http_and_malformed_success_are_distinct() -> None:
    delays: list[timedelta] = []

    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request, json={"code": -1, "msg": "forbidden"})

    client = _client(httpx.MockTransport(forbidden), delays)
    with pytest.raises(BinanceHttpError) as caught:
        client.get_klines(source_symbol="BTCUSDT", window=WINDOW)
    assert caught.value.category is FailureCategory.CLIENT
    assert delays == []

    def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json=_fixture("malformed_kline.json"))

    client = _client(httpx.MockTransport(malformed), delays)
    with pytest.raises(BinancePayloadError):
        client.get_klines(source_symbol="BTCUSDT", window=WINDOW)
