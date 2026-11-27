"""Strict Pydantic DTOs for documented Binance public REST payloads."""

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
)

from app.infrastructure.market_data.binance.errors import BinancePayloadError

KlinePayload = tuple[
    StrictInt,
    StrictStr,
    StrictStr,
    StrictStr,
    StrictStr,
    StrictStr,
    StrictInt,
    StrictStr,
    StrictInt,
    StrictStr,
    StrictStr,
    StrictStr,
]


class BinanceKlineDto(RootModel[KlinePayload]):
    """The documented 12-element `/api/v3/klines` tuple."""

    model_config = ConfigDict(frozen=True)

    @property
    def open_time_milliseconds(self) -> int:
        return self.root[0]

    @property
    def open_price(self) -> str:
        return self.root[1]

    @property
    def high_price(self) -> str:
        return self.root[2]

    @property
    def low_price(self) -> str:
        return self.root[3]

    @property
    def close_price(self) -> str:
        return self.root[4]

    @property
    def base_volume(self) -> str:
        return self.root[5]

    @property
    def close_time_milliseconds(self) -> int:
        return self.root[6]

    @property
    def trade_count(self) -> int:
        return self.root[8]


class BinanceSymbolFilterDto(BaseModel):
    """Heterogeneous symbol filter with exact strings for Decimal fields."""

    model_config = ConfigDict(extra="allow", frozen=True, populate_by_name=True)

    filter_type: StrictStr = Field(alias="filterType")
    min_price: StrictStr | None = Field(default=None, alias="minPrice")
    tick_size: StrictStr | None = Field(default=None, alias="tickSize")
    min_quantity: StrictStr | None = Field(default=None, alias="minQty")
    step_size: StrictStr | None = Field(default=None, alias="stepSize")
    min_notional: StrictStr | None = Field(default=None, alias="minNotional")


class BinanceSymbolDto(BaseModel):
    """Relevant public fields for one Binance Spot symbol."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

    symbol: StrictStr
    status: StrictStr
    base_asset: StrictStr = Field(alias="baseAsset")
    quote_asset: StrictStr = Field(alias="quoteAsset")
    is_spot_trading_allowed: StrictBool = Field(alias="isSpotTradingAllowed")
    order_types: tuple[StrictStr, ...] = Field(alias="orderTypes")
    filters: tuple[BinanceSymbolFilterDto, ...]


class BinanceExchangeInfoDto(BaseModel):
    """Relevant public exchange-info response fields."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

    timezone: StrictStr
    server_time_milliseconds: StrictInt = Field(alias="serverTime")
    symbols: tuple[BinanceSymbolDto, ...]


class BinanceErrorDto(BaseModel):
    """Documented Binance error body."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    code: StrictInt
    msg: StrictStr


def parse_kline_payload(payload: object) -> tuple[BinanceKlineDto, ...]:
    """Validate a complete kline response without coercing scalar values."""
    if not isinstance(payload, list):
        raise BinancePayloadError("Binance kline response must be an array")
    try:
        return tuple(BinanceKlineDto.model_validate(row) for row in payload)
    except ValidationError as exc:
        raise BinancePayloadError("Binance kline response has an invalid row") from exc


def parse_exchange_info_payload(payload: object) -> BinanceExchangeInfoDto:
    """Validate exchange information required by the simulator."""
    try:
        return BinanceExchangeInfoDto.model_validate(payload)
    except ValidationError as exc:
        raise BinancePayloadError("Binance exchange-info response is invalid") from exc


def parse_error_payload(payload: object) -> BinanceErrorDto | None:
    """Parse optional error details without masking the HTTP classification."""
    try:
        return BinanceErrorDto.model_validate(payload)
    except ValidationError:
        return None
