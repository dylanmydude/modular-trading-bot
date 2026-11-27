"""Pure conservative entry position sizing using exact Decimal arithmetic."""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from app.domain.models.configuration import RiskLimits
from app.domain.models.market_data import InstrumentRules
from app.domain.value_objects.money import (
    ensure_decimal,
    ensure_non_negative_decimal,
    ensure_positive_decimal,
    ensure_rate,
)
from app.risk.limits import DEFAULT_RISK_LIMITS
from app.risk.rationale_codes import RiskRationaleCode, order_risk_rationales


@dataclass(frozen=True, slots=True)
class PositionSizingInputs:
    """Exact facts needed by the authoritative entry-sizing equation."""

    current_equity: Decimal
    available_quote_balance: Decimal
    stop_distance: Decimal
    estimated_buy_fill_price: Decimal
    fee_rate: Decimal
    instrument_rules: InstrumentRules

    def __post_init__(self) -> None:
        ensure_non_negative_decimal(self.current_equity, "current equity")
        ensure_non_negative_decimal(
            self.available_quote_balance,
            "available quote balance",
        )
        ensure_decimal(self.stop_distance, "stop distance")
        ensure_positive_decimal(
            self.estimated_buy_fill_price,
            "estimated buy fill price",
        )
        ensure_rate(self.fee_rate, "fee rate")
        if not isinstance(self.instrument_rules, InstrumentRules):
            raise TypeError("instrument rules must be an InstrumentRules value")


@dataclass(frozen=True, slots=True)
class PositionSizingResult:
    """Immutable sizing terms, limiting ties and final filter outcome."""

    risk_quantity: Decimal | None
    notional_quantity: Decimal | None
    affordable_quantity: Decimal | None
    unrounded_quantity: Decimal
    rounded_quantity: Decimal
    estimated_notional: Decimal
    limiting_codes: tuple[RiskRationaleCode, ...]
    rejection_codes: tuple[RiskRationaleCode, ...]

    @property
    def approved_quantity(self) -> Decimal | None:
        """Return authoritative quantity only when every filter passes."""
        if self.rejection_codes:
            return None
        return self.rounded_quantity


class PositionSizer:
    """Calculate the minimum of all three fixed entry quantity limits."""

    def __init__(
        self,
        limits: RiskLimits = DEFAULT_RISK_LIMITS,
        *,
        decimal_precision: int = 38,
    ) -> None:
        if not isinstance(limits, RiskLimits):
            raise TypeError("limits must be a RiskLimits value")
        if (
            not isinstance(decimal_precision, int)
            or isinstance(decimal_precision, bool)
            or decimal_precision < 1
        ):
            raise ValueError("decimal precision must be a positive integer")
        self._limits = limits
        self._decimal_context = Context(prec=decimal_precision, rounding=ROUND_HALF_EVEN)

    def size(self, inputs: PositionSizingInputs) -> PositionSizingResult:
        """Apply fixed caps, round down once and reject failed minimums."""
        if not isinstance(inputs, PositionSizingInputs):
            raise TypeError("position sizing requires PositionSizingInputs")
        if inputs.stop_distance <= 0:
            return PositionSizingResult(
                risk_quantity=None,
                notional_quantity=None,
                affordable_quantity=None,
                unrounded_quantity=Decimal(0),
                rounded_quantity=Decimal(0),
                estimated_notional=Decimal(0),
                limiting_codes=(),
                rejection_codes=(RiskRationaleCode.REJECT_NON_POSITIVE_STOP,),
            )

        with localcontext(self._decimal_context):
            risk_quantity = (
                self._limits.risk_per_trade_rate
                * inputs.current_equity
                / inputs.stop_distance
            )
            notional_quantity = (
                self._limits.maximum_notional_rate
                * inputs.current_equity
                / inputs.estimated_buy_fill_price
            )
            affordable_quantity = inputs.available_quote_balance / (
                inputs.estimated_buy_fill_price * (Decimal(1) + inputs.fee_rate)
            )
            unrounded_quantity = min(
                risk_quantity,
                notional_quantity,
                affordable_quantity,
            )
            rounded_quantity = _round_down(
                unrounded_quantity,
                inputs.instrument_rules.quantity_step,
            )
            while rounded_quantity > 0 and (
                rounded_quantity * inputs.stop_distance
                > self._limits.risk_per_trade_rate * inputs.current_equity
                or rounded_quantity * inputs.estimated_buy_fill_price
                > self._limits.maximum_notional_rate * inputs.current_equity
                or rounded_quantity
                * inputs.estimated_buy_fill_price
                * (Decimal(1) + inputs.fee_rate)
                > inputs.available_quote_balance
            ):
                rounded_quantity -= inputs.instrument_rules.quantity_step
            estimated_notional = rounded_quantity * inputs.estimated_buy_fill_price

        limiting: list[RiskRationaleCode] = []
        if risk_quantity == unrounded_quantity:
            limiting.append(RiskRationaleCode.LIMIT_RISK_PER_TRADE)
        if notional_quantity == unrounded_quantity:
            limiting.append(RiskRationaleCode.LIMIT_MAXIMUM_NOTIONAL)
        if affordable_quantity == unrounded_quantity:
            limiting.append(RiskRationaleCode.LIMIT_AVAILABLE_BALANCE)

        rejections: list[RiskRationaleCode] = []
        one_step_cost = (
            inputs.instrument_rules.quantity_step
            * inputs.estimated_buy_fill_price
            * (Decimal(1) + inputs.fee_rate)
        )
        if (
            rounded_quantity <= 0
            and inputs.available_quote_balance < one_step_cost
        ):
            rejections.append(RiskRationaleCode.REJECT_INSUFFICIENT_BALANCE)
        if rounded_quantity < inputs.instrument_rules.minimum_quantity:
            rejections.append(RiskRationaleCode.REJECT_MINIMUM_QUANTITY)
        if estimated_notional < inputs.instrument_rules.minimum_notional:
            rejections.append(RiskRationaleCode.REJECT_MINIMUM_NOTIONAL)

        return PositionSizingResult(
            risk_quantity=risk_quantity,
            notional_quantity=notional_quantity,
            affordable_quantity=affordable_quantity,
            unrounded_quantity=unrounded_quantity,
            rounded_quantity=rounded_quantity,
            estimated_notional=estimated_notional,
            limiting_codes=order_risk_rationales(limiting),
            rejection_codes=order_risk_rationales(rejections),
        )


def calculate_entry_position_size(
    inputs: PositionSizingInputs,
    limits: RiskLimits = DEFAULT_RISK_LIMITS,
) -> PositionSizingResult:
    """Convenience function for one authoritative pure sizing calculation."""
    return PositionSizer(limits).size(inputs)


def _round_down(quantity: Decimal, quantity_step: Decimal) -> Decimal:
    ensure_non_negative_decimal(quantity, "quantity")
    ensure_positive_decimal(quantity_step, "quantity step")
    quantity_numerator, quantity_denominator = quantity.as_integer_ratio()
    step_numerator, step_denominator = quantity_step.as_integer_ratio()
    step_count = (quantity_numerator * step_denominator) // (
        quantity_denominator * step_numerator
    )
    return step_count * quantity_step


__all__ = [
    "PositionSizer",
    "PositionSizingInputs",
    "PositionSizingResult",
    "calculate_entry_position_size",
]
