"""Mapping from Binance DTOs into exchange-neutral domain values."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import (
    BTC_USDT,
    ETH_USDT,
    VERSION_ONE_INSTRUMENTS,
    CandleValidationStatus,
    CompletedCandle,
    InstrumentId,
    InstrumentRules,
)
from app.domain.value_objects.identifiers import CandleId, InstrumentRuleVersionId
from app.domain.value_objects.time import CandleInterval, ensure_utc
from app.infrastructure.market_data.binance.dto import (
    BinanceExchangeInfoDto,
    BinanceKlineDto,
    BinanceSymbolDto,
    BinanceSymbolFilterDto,
)
from app.infrastructure.market_data.binance.errors import (
    BinanceIncompleteCandleError,
    BinancePayloadError,
    BinanceUnsupportedRequestError,
)
from app.infrastructure.market_data.binance.pagination import milliseconds_to_datetime

CANDLE_NAMESPACE = UUID("6065f5f4-bac6-5abe-bba5-90c13545d711")
_RULE_NAMESPACE = UUID("c5df2f0a-658a-52dd-b884-a1e2b57655de")

BINANCE_SYMBOL_BY_INSTRUMENT = {
    BTC_USDT: "BTCUSDT",
    ETH_USDT: "ETHUSDT",
}


def require_version_one_instrument(instrument: InstrumentId) -> str:
    """Map one fixed canonical instrument to its Binance symbol."""
    if not isinstance(instrument, InstrumentId):
        raise TypeError("instrument must be an InstrumentId")
    if instrument not in VERSION_ONE_INSTRUMENTS:
        raise BinanceUnsupportedRequestError(
            f"instrument {instrument} is outside the version-one Binance scope"
        )
    return BINANCE_SYMBOL_BY_INSTRUMENT[instrument]


def require_version_one_interval(interval: CandleInterval) -> None:
    """Reject intervals outside the fixed 15-minute scope."""
    if interval is not CandleInterval.FIFTEEN_MINUTES:
        raise BinanceUnsupportedRequestError(
            "version one supports only completed 15-minute Binance candles"
        )


def source_identity(source_symbol: str, interval: CandleInterval, open_time_ms: int) -> str:
    """Build a stable source identity from Binance's documented kline key."""
    return f"BINANCE:{source_symbol}:{interval.value}:{open_time_ms}"


def stable_candle_id(identity: str) -> CandleId:
    """Derive the canonical candle identity from its public source identity."""
    return CandleId.from_stable_key(CANDLE_NAMESPACE, identity)


def _decimal_from_source(value: str, field_name: str) -> Decimal:
    if not isinstance(value, str):
        raise BinancePayloadError(f"Binance {field_name} must be a decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise BinancePayloadError(f"Binance {field_name} is not a valid decimal") from exc
    if not result.is_finite():
        raise BinancePayloadError(f"Binance {field_name} must be finite")
    return result


def _validate_kline_boundaries(
    kline: BinanceKlineDto,
    interval: CandleInterval,
) -> tuple[datetime, datetime]:
    require_version_one_interval(interval)
    open_timestamp = milliseconds_to_datetime(kline.open_time_milliseconds)
    close_timestamp = open_timestamp + interval.duration
    documented_close = milliseconds_to_datetime(kline.close_time_milliseconds)
    if documented_close != close_timestamp - timedelta(milliseconds=1):
        raise BinancePayloadError("Binance kline close time does not match its interval")
    return open_timestamp, close_timestamp


def map_completed_candle(
    *,
    kline: BinanceKlineDto,
    instrument: InstrumentId,
    interval: CandleInterval,
    observation_timestamp: datetime,
) -> CompletedCandle:
    """Map a source row only after its exact close boundary has passed."""
    symbol = require_version_one_instrument(instrument)
    open_timestamp, close_timestamp = _validate_kline_boundaries(kline, interval)
    observed_at = ensure_utc(observation_timestamp, "observation timestamp")
    if observed_at < close_timestamp:
        raise BinanceIncompleteCandleError("Binance kline is not yet completed")
    identity = source_identity(symbol, interval, kline.open_time_milliseconds)
    return CompletedCandle(
        candle_id=stable_candle_id(identity),
        instrument=instrument,
        interval=interval,
        open_timestamp=open_timestamp,
        close_timestamp=close_timestamp,
        open=_decimal_from_source(kline.open_price, "open"),
        high=_decimal_from_source(kline.high_price, "high"),
        low=_decimal_from_source(kline.low_price, "low"),
        close=_decimal_from_source(kline.close_price, "close"),
        volume=_decimal_from_source(kline.base_volume, "volume"),
        source_identity=identity,
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )


def map_completed_candle_event(
    *,
    kline: BinanceKlineDto,
    instrument: InstrumentId,
    interval: CandleInterval,
    observation_timestamp: datetime,
) -> CompletedCandleEvent:
    """Map a confirmed source row into the close-only event type."""
    return CompletedCandleEvent.from_candle(
        map_completed_candle(
            kline=kline,
            instrument=instrument,
            interval=interval,
            observation_timestamp=observation_timestamp,
        )
    )


def map_executable_open_event(
    *,
    kline: BinanceKlineDto,
    instrument: InstrumentId,
    interval: CandleInterval,
    observation_timestamp: datetime,
) -> ExecutableOpenEvent:
    """Project only Binance's open time and open price into execution."""
    symbol = require_version_one_instrument(instrument)
    require_version_one_interval(interval)
    opening_timestamp = milliseconds_to_datetime(kline.open_time_milliseconds)
    return ExecutableOpenEvent(
        instrument=instrument,
        interval=interval,
        opening_timestamp=opening_timestamp,
        executable_reference_open_price=_decimal_from_source(kline.open_price, "open"),
        source_identity=source_identity(symbol, interval, kline.open_time_milliseconds),
        observation_timestamp=observation_timestamp,
    )


def _one_filter(
    symbol: BinanceSymbolDto,
    filter_type: str,
) -> BinanceSymbolFilterDto:
    matches = tuple(item for item in symbol.filters if item.filter_type == filter_type)
    if len(matches) != 1:
        raise BinancePayloadError(
            f"Binance symbol {symbol.symbol} must contain exactly one {filter_type} filter"
        )
    return matches[0]


def _minimum_notional(symbol: BinanceSymbolDto) -> str:
    filters = tuple(
        item for item in symbol.filters if item.filter_type in {"MIN_NOTIONAL", "NOTIONAL"}
    )
    values = {item.min_notional for item in filters if item.min_notional is not None}
    if len(values) != 1:
        raise BinancePayloadError(
            f"Binance symbol {symbol.symbol} has no unambiguous minimum notional"
        )
    return values.pop()


def map_instrument_rules(
    *,
    exchange_info: BinanceExchangeInfoDto,
    instrument: InstrumentId,
    observation_timestamp: datetime,
) -> InstrumentRules:
    """Map current public symbol filters into exchange-neutral rules."""
    symbol_name = require_version_one_instrument(instrument)
    observed_at = ensure_utc(observation_timestamp, "observation timestamp")
    if exchange_info.timezone != "UTC":
        raise BinancePayloadError("Binance exchange-info timezone must be UTC")
    matching_symbols = tuple(item for item in exchange_info.symbols if item.symbol == symbol_name)
    if len(matching_symbols) != 1:
        raise BinancePayloadError(
            f"Binance exchange-info must contain exactly one {symbol_name} symbol"
        )
    symbol = matching_symbols[0]
    if (
        symbol.status != "TRADING"
        or not symbol.is_spot_trading_allowed
        or "MARKET" not in symbol.order_types
        or symbol.base_asset != instrument.base_asset
        or symbol.quote_asset != instrument.quote_asset
    ):
        raise BinancePayloadError(
            f"Binance symbol {symbol_name} is not eligible for spot market use"
        )

    price_filter = _one_filter(symbol, "PRICE_FILTER")
    lot_filter = _one_filter(symbol, "LOT_SIZE")
    if price_filter.tick_size is None:
        raise BinancePayloadError("Binance PRICE_FILTER is missing tickSize")
    if lot_filter.min_quantity is None or lot_filter.step_size is None:
        raise BinancePayloadError("Binance LOT_SIZE is missing minQty or stepSize")

    minimum_quantity = _decimal_from_source(lot_filter.min_quantity, "minimum quantity")
    quantity_step = _decimal_from_source(lot_filter.step_size, "quantity step")
    price_tick = _decimal_from_source(price_filter.tick_size, "price tick")
    minimum_notional = _decimal_from_source(
        _minimum_notional(symbol),
        "minimum notional",
    )
    effective_from = milliseconds_to_datetime(exchange_info.server_time_milliseconds)
    version_key = ":".join(
        (
            "BINANCE",
            symbol_name,
            format(minimum_quantity, "f"),
            format(quantity_step, "f"),
            format(price_tick, "f"),
            format(minimum_notional, "f"),
        )
    )
    return InstrumentRules(
        version_id=InstrumentRuleVersionId.from_stable_key(_RULE_NAMESPACE, version_key),
        instrument=instrument,
        minimum_quantity=minimum_quantity,
        quantity_step=quantity_step,
        price_tick=price_tick,
        minimum_notional=minimum_notional,
        effective_from=effective_from,
        observed_at=observed_at,
    )
