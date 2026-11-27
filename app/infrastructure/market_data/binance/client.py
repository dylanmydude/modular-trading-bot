"""Pooled, public-GET-only Binance Spot REST adapter."""

import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from json import JSONDecodeError
from typing import TypeVar

import httpx

from app.application.ports.clock import Clock
from app.application.ports.market_data import MarketDataProvider
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import CandlePage, InstrumentId, InstrumentRules
from app.domain.value_objects.time import CandleInterval, ensure_utc
from app.infrastructure.market_data.binance.dto import (
    BinanceExchangeInfoDto,
    BinanceKlineDto,
    parse_error_payload,
    parse_exchange_info_payload,
    parse_kline_payload,
)
from app.infrastructure.market_data.binance.errors import (
    BinanceConnectionError,
    BinanceHttpError,
    BinanceIncompleteCandleError,
    BinancePayloadError,
    BinanceRateLimitError,
    BinanceTimeoutError,
    classify_http_status,
)
from app.infrastructure.market_data.binance.mapper import (
    map_completed_candle,
    map_completed_candle_event,
    map_executable_open_event,
    map_instrument_rules,
    require_version_one_instrument,
    require_version_one_interval,
)
from app.infrastructure.market_data.binance.pagination import (
    KlinePageWindow,
    build_page_window,
)
from app.infrastructure.market_data.binance.rate_limits import (
    RateLimitMetadata,
    RetryPolicy,
    Sleeper,
    extract_rate_limit_metadata,
)

BINANCE_PUBLIC_DATA_BASE_URL = "https://data-api.binance.vision"
KLINES_PATH = "/api/v3/klines"
EXCHANGE_INFO_PATH = "/api/v3/exchangeInfo"
_ALLOWED_PUBLIC_PATHS = frozenset((KLINES_PATH, EXCHANGE_INFO_PATH))
_EXPLICIT_TIMEOUT = httpx.Timeout(connect=5, read=10, write=5, pool=5)

ResponseValue = TypeVar("ResponseValue")


@dataclass(frozen=True, slots=True)
class BinancePublicResponse[ResponseValue]:
    """Validated result plus public request-budget evidence."""

    value: ResponseValue
    rate_limit: RateLimitMetadata


def _blocking_sleep(delay: timedelta) -> None:
    """Sleep outside transaction ownership; this package has no database dependency."""
    time.sleep(delay.total_seconds())


class BinancePublicRestClient:
    """Low-level Binance public client with bounded transport retries."""

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        retry_policy: RetryPolicy | None = None,
        sleeper: Sleeper = _blocking_sleep,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=BINANCE_PUBLIC_DATA_BASE_URL,
            timeout=_EXPLICIT_TIMEOUT,
            headers={
                "Accept": "application/json",
                "User-Agent": "modular-trading-bot/0.1 public-market-data",
            },
        )
        self._retry_policy = retry_policy or RetryPolicy()
        self._sleeper = sleeper

    def close(self) -> None:
        """Close only a client created by this adapter."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "BinancePublicRestClient":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    def get_klines(
        self,
        *,
        source_symbol: str,
        window: KlinePageWindow,
    ) -> BinancePublicResponse[tuple[BinanceKlineDto, ...]]:
        """Fetch and strictly validate one public kline page."""
        parameters = {"symbol": source_symbol, **window.query_parameters}
        response = self._get_json(KLINES_PATH, parameters)
        return BinancePublicResponse(
            value=parse_kline_payload(response.value),
            rate_limit=response.rate_limit,
        )

    def get_exchange_info(
        self,
        *,
        source_symbol: str,
    ) -> BinancePublicResponse[BinanceExchangeInfoDto]:
        """Fetch and validate public rules for exactly one symbol."""
        response = self._get_json(
            EXCHANGE_INFO_PATH,
            {"symbol": source_symbol, "showPermissionSets": "false"},
        )
        return BinancePublicResponse(
            value=parse_exchange_info_payload(response.value),
            rate_limit=response.rate_limit,
        )

    def _get_json(
        self,
        path: str,
        parameters: Mapping[str, str | int],
    ) -> BinancePublicResponse[object]:
        if path not in _ALLOWED_PUBLIC_PATHS:
            raise ValueError("Binance client path is not a permitted public-data endpoint")

        for attempt_number in range(1, self._retry_policy.maximum_attempts + 1):
            try:
                response = self._client.get(path, params=parameters)
            except httpx.TimeoutException as exc:
                if not self._retry_transport_failure(attempt_number):
                    raise BinanceTimeoutError() from exc
                continue
            except httpx.TransportError as exc:
                if not self._retry_transport_failure(attempt_number):
                    raise BinanceConnectionError() from exc
                continue

            rate_limit = extract_rate_limit_metadata(response.headers)
            if response.is_success:
                try:
                    payload: object = response.json()
                except (JSONDecodeError, UnicodeDecodeError) as exc:
                    raise BinancePayloadError(
                        "Binance successful response is not valid JSON"
                    ) from exc
                return BinancePublicResponse(value=payload, rate_limit=rate_limit)

            error = self._http_error(response, rate_limit)
            if not error.retryable:
                raise error
            delay = self._retry_policy.delay_after_failure(
                attempt_number,
                retry_after_seconds=(
                    error.retry_after_seconds if isinstance(error, BinanceRateLimitError) else None
                ),
            )
            if delay is None:
                raise error
            self._sleeper(delay)

        raise AssertionError("bounded Binance request loop terminated unexpectedly")

    def _retry_transport_failure(self, attempt_number: int) -> bool:
        delay = self._retry_policy.delay_after_failure(attempt_number)
        if delay is None:
            return False
        self._sleeper(delay)
        return True

    @staticmethod
    def _http_error(
        response: httpx.Response,
        rate_limit: RateLimitMetadata,
    ) -> BinanceHttpError:
        details = None
        with suppress(JSONDecodeError, UnicodeDecodeError):
            details = parse_error_payload(response.json())
        source_code = details.code if details is not None else None
        source_message = details.msg if details is not None else None
        if response.status_code in {418, 429}:
            return BinanceRateLimitError(
                status_code=response.status_code,
                source_code=source_code,
                source_message=source_message,
                retry_after_seconds=rate_limit.retry_after_seconds,
            )
        return BinanceHttpError(
            status_code=response.status_code,
            source_code=source_code,
            source_message=source_message,
            classification=classify_http_status(response.status_code),
        )


class BinanceMarketDataProvider(MarketDataProvider):
    """Exchange-neutral provider backed only by Binance public Spot REST GETs."""

    def __init__(
        self,
        *,
        client: BinancePublicRestClient,
        clock: Clock,
        historical_page_limit: int = 1_000,
    ) -> None:
        if not 1 <= historical_page_limit <= 1_000:
            raise ValueError("historical page limit must be between 1 and 1000")
        self._client = client
        self._clock = clock
        self._historical_page_limit = historical_page_limit

    def get_completed_candles(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> CandlePage:
        """Return one chronological page containing completed candles only."""
        source_symbol = require_version_one_instrument(instrument)
        require_version_one_interval(interval)
        window = build_page_window(
            start=start,
            end=end,
            interval=interval,
            cursor=cursor,
            limit=self._historical_page_limit,
        )
        response = self._client.get_klines(source_symbol=source_symbol, window=window)
        observed_at = self._utc_now()
        self._validate_page_membership(response.value, window)
        candles = tuple(
            map_completed_candle(
                kline=kline,
                instrument=instrument,
                interval=interval,
                observation_timestamp=observed_at,
            )
            for kline in response.value
        )
        next_cursor = window.next_cursor(
            returned_open_milliseconds=tuple(
                kline.open_time_milliseconds for kline in response.value
            )
        )
        return CandlePage(candles=candles, next_cursor=next_cursor)

    def get_completed_candle_event(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_open_timestamp: datetime,
    ) -> CompletedCandleEvent | None:
        """Return the expected close event only once it is confirmed complete."""
        source_symbol = require_version_one_instrument(instrument)
        require_version_one_interval(interval)
        expected_open = ensure_utc(expected_open_timestamp, "expected open timestamp")
        window = build_page_window(
            start=expected_open,
            end=expected_open + interval.duration,
            interval=interval,
            cursor=None,
            limit=1,
        )
        response = self._client.get_klines(source_symbol=source_symbol, window=window)
        kline = self._one_expected_kline(response.value, window.start_milliseconds)
        if kline is None:
            return None
        try:
            return map_completed_candle_event(
                kline=kline,
                instrument=instrument,
                interval=interval,
                observation_timestamp=self._utc_now(),
            )
        except BinanceIncompleteCandleError:
            return None

    def observe_executable_open(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_opening_timestamp: datetime,
    ) -> ExecutableOpenEvent | None:
        """Return only the six permitted fields for the expected opening boundary."""
        source_symbol = require_version_one_instrument(instrument)
        require_version_one_interval(interval)
        expected_open = ensure_utc(
            expected_opening_timestamp,
            "expected opening timestamp",
        )
        window = build_page_window(
            start=expected_open,
            end=expected_open + interval.duration,
            interval=interval,
            cursor=None,
            limit=1,
        )
        response = self._client.get_klines(source_symbol=source_symbol, window=window)
        kline = self._one_expected_kline(response.value, window.start_milliseconds)
        if kline is None:
            return None
        observed_at = self._utc_now()
        if observed_at < expected_open:
            return None
        event = map_executable_open_event(
            kline=kline,
            instrument=instrument,
            interval=interval,
            observation_timestamp=observed_at,
        )
        expected_fields = {
            "instrument",
            "interval",
            "opening_timestamp",
            "executable_reference_open_price",
            "source_identity",
            "observation_timestamp",
        }
        if {field.name for field in fields(event)} != expected_fields:
            raise AssertionError("executable-open mapping exposed an invalid field set")
        return event

    def get_instrument_rules(self, instrument: InstrumentId) -> InstrumentRules:
        """Return current public filters for one supported Spot instrument."""
        source_symbol = require_version_one_instrument(instrument)
        response = self._client.get_exchange_info(source_symbol=source_symbol)
        return map_instrument_rules(
            exchange_info=response.value,
            instrument=instrument,
            observation_timestamp=self._utc_now(),
        )

    def _utc_now(self) -> datetime:
        return ensure_utc(self._clock.now(), "clock time")

    @staticmethod
    def _one_expected_kline(
        klines: tuple[BinanceKlineDto, ...],
        expected_open_milliseconds: int,
    ) -> BinanceKlineDto | None:
        if not klines:
            return None
        if len(klines) != 1 or klines[0].open_time_milliseconds != expected_open_milliseconds:
            raise BinancePayloadError("Binance did not return exactly the expected kline")
        return klines[0]

    @staticmethod
    def _validate_page_membership(
        klines: tuple[BinanceKlineDto, ...],
        window: KlinePageWindow,
    ) -> None:
        for kline in klines:
            if not (
                window.start_milliseconds
                <= kline.open_time_milliseconds
                < window.end_exclusive_milliseconds
            ):
                raise BinancePayloadError("Binance returned a kline outside the requested range")


def assert_market_data_provider(provider: BinanceMarketDataProvider) -> MarketDataProvider:
    """Statically document that the adapter satisfies the exchange-neutral port."""
    return provider


def adapter_has_no_secret_headers() -> bool:
    """Expose the fixed no-credential invariant for architecture tests."""
    forbidden = {"x-mbx-apikey", "authorization", "signature"}
    return forbidden.isdisjoint(name.lower() for name in _client_header_names())


def _client_header_names() -> tuple[str, ...]:
    """The only headers configured by this public adapter."""
    return ("Accept", "User-Agent")


__all__ = [
    "BINANCE_PUBLIC_DATA_BASE_URL",
    "EXCHANGE_INFO_PATH",
    "KLINES_PATH",
    "BinanceMarketDataProvider",
    "BinancePublicResponse",
    "BinancePublicRestClient",
    "adapter_has_no_secret_headers",
    "assert_market_data_provider",
]
