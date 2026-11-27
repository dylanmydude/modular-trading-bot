"""Immutable Pydantic models for effective run and session configuration."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from app.domain.models.configuration import OperatingMode, RoundingPolicy

SupportedInstrument = Literal["BTC/USDT", "ETH/USDT"]


def _parse_decimal(value: object) -> Decimal:
    """Accept exact Decimal or canonical decimal text, never binary numeric input."""
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = Decimal(value)
        except InvalidOperation as error:
            raise ValueError("value must be valid decimal text") from error
    else:
        raise ValueError("value must be a Decimal or decimal string; binary floats are forbidden")
    if not parsed.is_finite():
        raise ValueError("decimal value must be finite")
    return parsed


ExactDecimal = Annotated[Decimal, BeforeValidator(_parse_decimal)]


class FrozenConfigurationModel(BaseModel):
    """Shared fail-closed behaviour for snapshot configuration sections."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)


class StrategyConfiguration(FrozenConfigurationModel):
    """Fixed strategy identity with configurable numeric parameters."""

    strategy_name: Literal["vwap_momentum"] = "vwap_momentum"
    strategy_version: Literal["1.0.0"] = "1.0.0"
    strategy_class: Literal["VwapMomentumStrategy"] = "VwapMomentumStrategy"
    fast_ema_period: StrictInt = Field(default=9, gt=0)
    slow_ema_period: StrictInt = Field(default=21, gt=0)
    volume_lookback: StrictInt = Field(default=20, gt=0)
    volume_multiplier: ExactDecimal = Decimal("1.5")
    atr_period: StrictInt = Field(default=14, gt=0)
    stop_loss_atr_multiple: ExactDecimal = Decimal("1.5")
    reward_to_risk_multiple: ExactDecimal = Decimal("2.0")
    maximum_holding_candles: StrictInt = Field(default=16, gt=0)
    vwap_kind: Literal["daily_session"] = "daily_session"
    vwap_timezone: Literal["UTC"] = "UTC"
    vwap_reset_time: Literal["00:00"] = "00:00"
    typical_price_fields: tuple[Literal["high", "low", "close"], ...] = (
        "high",
        "low",
        "close",
    )
    rolling_24_hour_vwap: Literal[False] = False

    @model_validator(mode="after")
    def validate_parameters(self) -> Self:
        """Require positive multipliers and a distinct fast/slow EMA ordering."""
        if self.fast_ema_period >= self.slow_ema_period:
            raise ValueError("fast EMA period must be less than slow EMA period")
        for field_name, value in (
            ("volume multiplier", self.volume_multiplier),
            ("stop-loss ATR multiple", self.stop_loss_atr_multiple),
            ("reward-to-risk multiple", self.reward_to_risk_multiple),
        ):
            if value <= 0:
                raise ValueError(f"{field_name} must be positive")
        if self.typical_price_fields != ("high", "low", "close"):
            raise ValueError("version-one typical price fields are fixed")
        return self


class RiskConfiguration(FrozenConfigurationModel):
    """Conservative version-one risk defaults and hard safety restrictions."""

    risk_per_trade_rate: ExactDecimal = Decimal("0.005")
    maximum_notional_rate_per_instrument: ExactDecimal = Decimal("0.20")
    maximum_daily_realised_loss_rate: ExactDecimal = Decimal("0.02")
    consecutive_losing_trade_limit: StrictInt = Field(default=3, gt=0)
    maximum_open_positions_per_instrument: Literal[1] = 1
    leverage_enabled: Literal[False] = False
    margin_enabled: Literal[False] = False
    short_selling_enabled: Literal[False] = False
    scaling_in_enabled: Literal[False] = False
    automatic_risk_override_enabled: Literal[False] = False

    @model_validator(mode="after")
    def validate_rates(self) -> Self:
        """Require every configured risk fraction to be positive and at most one."""
        for field_name, value in (
            ("risk per trade", self.risk_per_trade_rate),
            ("maximum notional", self.maximum_notional_rate_per_instrument),
            ("maximum daily realised loss", self.maximum_daily_realised_loss_rate),
        ):
            if value <= 0 or value > 1:
                raise ValueError(f"{field_name} rate must be in the range (0, 1]")
        return self


class ExecutionConfiguration(FrozenConfigurationModel):
    """Deterministic complete-fill simulated market execution assumptions."""

    fee_rate: ExactDecimal = Decimal("0.0010")
    total_spread_rate: ExactDecimal = Decimal("0.0002")
    adverse_slippage_rate: ExactDecimal = Decimal("0.0001")
    execution_delay_intervals: StrictInt = Field(default=1, gt=0)
    order_type: Literal["simulated_market"] = "simulated_market"
    complete_fills_only: Literal[True] = True
    partial_fills_enabled: Literal[False] = False
    limit_orders_enabled: Literal[False] = False
    order_book_simulation_enabled: Literal[False] = False
    buy_price_rounding: Literal["up"] = "up"
    sell_price_rounding: Literal["down"] = "down"
    quantity_rounding: Literal["down"] = "down"
    reference_price: Literal["next_executable_open"] = "next_executable_open"

    @model_validator(mode="after")
    def validate_rates(self) -> Self:
        """Require each non-negative execution rate to be a decimal fraction."""
        for field_name, value in (
            ("fee", self.fee_rate),
            ("spread", self.total_spread_rate),
            ("slippage", self.adverse_slippage_rate),
        ):
            if value < 0 or value > 1:
                raise ValueError(f"{field_name} rate must be in the range [0, 1]")
        return self


class DataConfiguration(FrozenConfigurationModel):
    """Fixed public completed-candle data scope."""

    provider: Literal["binance_public_spot"] = "binance_public_spot"
    instruments: tuple[SupportedInstrument, ...] = ("BTC/USDT", "ETH/USDT")
    interval: Literal["15m"] = "15m"
    completed_candles_only: Literal[True] = True
    paper_stale_after_seconds: StrictInt = Field(default=60, gt=0)
    block_new_entries_on_stale_data: Literal[True] = True
    block_new_entries_on_missing_data: Literal[True] = True
    block_new_entries_on_out_of_order_data: Literal[True] = True
    allow_forward_fill: Literal[False] = False
    rest_polling_only: Literal[True] = True

    @field_validator("instruments")
    @classmethod
    def validate_instruments(
        cls,
        value: tuple[SupportedInstrument, ...],
    ) -> tuple[SupportedInstrument, ...]:
        """Allow one or both fixed instruments without duplicates."""
        if not 1 <= len(value) <= 2:
            raise ValueError("version one requires one or two instruments")
        if len(value) != len(set(value)):
            raise ValueError("configured instruments must be unique")
        return value


class DecimalConfiguration(FrozenConfigurationModel):
    """Explicit reproducible Decimal precision and persistence scales."""

    precision: StrictInt = Field(default=38, gt=0)
    price_scale: StrictInt = Field(default=18, ge=0)
    quantity_scale: StrictInt = Field(default=18, ge=0)
    monetary_scale: StrictInt = Field(default=18, ge=0)
    indicator_scale: StrictInt = Field(default=18, ge=0)
    rate_scale: StrictInt = Field(default=12, ge=0)
    rounding: Literal["ROUND_HALF_EVEN"] = RoundingPolicy.HALF_EVEN.value
    binary_floating_point_allowed: Literal[False] = False

    @model_validator(mode="after")
    def validate_scales(self) -> Self:
        """Require every scale to fit inside the configured precision."""
        scales = (
            self.price_scale,
            self.quantity_scale,
            self.monetary_scale,
            self.indicator_scale,
            self.rate_scale,
        )
        if any(scale > self.precision for scale in scales):
            raise ValueError("decimal scales must not exceed precision")
        return self


class InstrumentRuleReference(FrozenConfigurationModel):
    """Immutable identity of the rules used for one configured instrument."""

    instrument: SupportedInstrument
    version_id: UUID


class EffectiveConfiguration(FrozenConfigurationModel):
    """Complete effective configuration suitable for immutable snapshotting."""

    schema_version: Literal[1] = 1
    mode: OperatingMode
    data: DataConfiguration = DataConfiguration()
    instrument_rule_versions: tuple[InstrumentRuleReference, ...]
    historical_dataset_id: UUID | None = None
    strategy: StrategyConfiguration = StrategyConfiguration()
    risk: RiskConfiguration = RiskConfiguration()
    execution: ExecutionConfiguration = ExecutionConfiguration()
    decimal_context: DecimalConfiguration = DecimalConfiguration()
    software_version: str = "0.1.0"

    @field_validator("software_version")
    @classmethod
    def validate_software_version(cls, value: str) -> str:
        """Require a non-empty reproducibility label."""
        if not value.strip():
            raise ValueError("software version must be non-empty")
        return value

    @model_validator(mode="after")
    def validate_context(self) -> Self:
        """Require exact rule coverage and mode-specific dataset identity."""
        instruments = set(self.data.instruments)
        referenced = [reference.instrument for reference in self.instrument_rule_versions]
        if len(referenced) != len(set(referenced)):
            raise ValueError("instrument rule references must be unique")
        if set(referenced) != instruments:
            raise ValueError("instrument rule references must exactly cover configured instruments")
        if self.mode is OperatingMode.BACKTEST and self.historical_dataset_id is None:
            raise ValueError("backtest configuration requires a historical dataset identity")
        if self.mode is OperatingMode.PAPER and self.historical_dataset_id is not None:
            raise ValueError("paper configuration must not reference a historical dataset")
        return self
