"""Framework-independent configuration vocabulary."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.domain.value_objects.money import ensure_positive_decimal, ensure_rate


class OperatingMode(StrEnum):
    """Permitted version-one operating modes."""

    BACKTEST = "backtest"
    PAPER = "paper"


class RoundingPolicy(StrEnum):
    """General deterministic Decimal rounding policy."""

    HALF_EVEN = "ROUND_HALF_EVEN"


@dataclass(frozen=True, slots=True)
class DecimalPolicy:
    """Precision and scale captured by every effective configuration."""

    precision: int = 38
    price_scale: int = 18
    quantity_scale: int = 18
    monetary_scale: int = 18
    rate_scale: int = 12
    rounding: RoundingPolicy = RoundingPolicy.HALF_EVEN

    def __post_init__(self) -> None:
        scales = (self.price_scale, self.quantity_scale, self.monetary_scale, self.rate_scale)
        if self.precision <= 0 or any(scale < 0 for scale in scales):
            raise ValueError("decimal precision and scales must be valid")
        if any(scale > self.precision for scale in scales):
            raise ValueError("decimal scales must not exceed precision")


@dataclass(frozen=True, slots=True)
class ExecutionAssumptions:
    """Exact deterministic simulated-execution assumptions."""

    fee_rate: Decimal = Decimal("0.0010")
    total_spread_rate: Decimal = Decimal("0.0002")
    adverse_slippage_rate: Decimal = Decimal("0.0001")
    execution_delay_intervals: int = 1

    def __post_init__(self) -> None:
        ensure_rate(self.fee_rate, "fee rate")
        ensure_rate(self.total_spread_rate, "total spread rate")
        ensure_rate(self.adverse_slippage_rate, "adverse slippage rate")
        if (
            not isinstance(self.execution_delay_intervals, int)
            or isinstance(self.execution_delay_intervals, bool)
            or self.execution_delay_intervals < 1
        ):
            raise ValueError("execution delay must be at least one interval")
        if self.total_spread_rate / Decimal(2) + self.adverse_slippage_rate >= Decimal(1):
            raise ValueError("execution costs must leave a positive sell fill price")

    @property
    def spread_rate(self) -> Decimal:
        """Expose the stored total spread using the specification's short name."""
        return self.total_spread_rate

    @property
    def slippage_rate(self) -> Decimal:
        """Expose adverse slippage using the specification's short name."""
        return self.adverse_slippage_rate

    @property
    def delay(self) -> int:
        """Expose the configured whole-candle delay."""
        return self.execution_delay_intervals


@dataclass(frozen=True, slots=True)
class RiskLimits:
    """Independent entry-risk limits represented as exact fractions."""

    risk_per_trade_rate: Decimal
    maximum_notional_rate: Decimal
    maximum_daily_realised_loss_rate: Decimal
    consecutive_loss_limit: int

    def __post_init__(self) -> None:
        ensure_rate(self.risk_per_trade_rate, "risk per trade rate")
        ensure_rate(self.maximum_notional_rate, "maximum notional rate")
        ensure_rate(self.maximum_daily_realised_loss_rate, "daily loss rate")
        if self.consecutive_loss_limit < 1:
            raise ValueError("consecutive loss limit must be positive")


@dataclass(frozen=True, slots=True)
class StopParameters:
    """Positive fixed stop and target configuration values."""

    atr_multiple: Decimal
    reward_to_risk_multiple: Decimal

    def __post_init__(self) -> None:
        ensure_positive_decimal(self.atr_multiple, "ATR multiple")
        ensure_positive_decimal(self.reward_to_risk_multiple, "reward-to-risk multiple")
