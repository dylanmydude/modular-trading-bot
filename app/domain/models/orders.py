"""Immutable simulated market-order and complete-fill contracts."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from enum import StrEnum

from app.domain.models.configuration import OperatingMode
from app.domain.models.intents import TradeSide
from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    FillId,
    IntentId,
    OrderId,
    PortfolioId,
    RiskDecisionId,
)
from app.domain.value_objects.money import (
    ensure_non_negative_decimal,
    ensure_positive_decimal,
    ensure_rate,
)
from app.domain.value_objects.time import ensure_utc


class OrderType(StrEnum):
    """Only the version-one simulated market type."""

    MARKET = "market"


class OrderStatus(StrEnum):
    """Recoverable complete-fill order lifecycle."""

    PENDING = "pending"
    DUE = "due"
    REJECTED = "rejected"
    FILLED = "filled"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExecutionTiming(StrEnum):
    """Only the version-one execution boundary."""

    NEXT_OPEN = "next_open"


@dataclass(frozen=True, slots=True)
class SimulatedOrder:
    """One deterministic simulated market order and its status projection."""

    order_id: OrderId
    approved_intent_id: IntentId
    initial_risk_decision_id: RiskDecisionId
    client_order_id: str
    configuration_id: ConfigurationId
    portfolio_id: PortfolioId
    instrument: InstrumentId
    side: TradeSide
    requested_quantity: Decimal
    due_opening_timestamp: datetime
    simulation_mode: OperatingMode
    fee_rate: Decimal
    spread_rate: Decimal
    slippage_rate: Decimal
    created_at: datetime
    status_updated_at: datetime
    status: OrderStatus = OrderStatus.PENDING
    final_risk_decision_id: RiskDecisionId | None = None
    final_quantity: Decimal | None = None
    failure_code: str | None = None
    failure_summary: str | None = None
    order_type: OrderType = OrderType.MARKET
    execution_timing: ExecutionTiming = ExecutionTiming.NEXT_OPEN

    def __post_init__(self) -> None:
        if not self.client_order_id.strip():
            raise ValueError("client order identifier must be non-empty")
        ensure_positive_decimal(self.requested_quantity, "requested order quantity")
        if self.final_quantity is not None:
            ensure_positive_decimal(self.final_quantity, "final order quantity")
        ensure_rate(self.fee_rate, "order fee rate")
        ensure_rate(self.spread_rate, "order spread rate")
        ensure_rate(self.slippage_rate, "order slippage rate")
        ensure_utc(self.due_opening_timestamp, "due opening timestamp")
        ensure_utc(self.created_at, "order creation timestamp")
        ensure_utc(self.status_updated_at, "order status update timestamp")
        if self.order_type is not OrderType.MARKET:
            raise ValueError("version one supports market orders only")
        if self.execution_timing is not ExecutionTiming.NEXT_OPEN:
            raise ValueError("version one supports next-open execution only")
        if self.status is OrderStatus.FILLED and (
            self.final_quantity is None or self.final_risk_decision_id is None
        ):
            raise ValueError("a filled order requires final risk and quantity")
        if self.status is OrderStatus.FAILED and not self.failure_code:
            raise ValueError("a failed order requires a failure code")
        if self.status is not OrderStatus.FAILED and self.failure_code is not None:
            raise ValueError("only a failed order may carry a failure code")
        if self.failure_summary is not None and not self.failure_summary.strip():
            raise ValueError("failure summary must be non-empty when present")

    @property
    def quantity(self) -> Decimal:
        """Compatibility view of the immutable initially approved quantity."""
        return self.requested_quantity


@dataclass(frozen=True, slots=True)
class Fill:
    """Exactly one complete simulated fill for a successful order."""

    fill_id: FillId
    order_id: OrderId
    configuration_id: ConfigurationId
    instrument: InstrumentId
    side: TradeSide
    quantity: Decimal
    reference_open_price: Decimal
    unrounded_price: Decimal
    price: Decimal
    notional: Decimal
    spread_amount: Decimal
    slippage_amount: Decimal
    fee: Decimal
    fee_asset: str
    filled_at: datetime
    execution_model_version: str
    fill_checksum: bytes

    def __post_init__(self) -> None:
        ensure_positive_decimal(self.quantity, "filled quantity")
        ensure_positive_decimal(self.reference_open_price, "reference open price")
        ensure_positive_decimal(self.unrounded_price, "unrounded fill price")
        ensure_positive_decimal(self.price, "fill price")
        ensure_positive_decimal(self.notional, "fill notional")
        ensure_non_negative_decimal(self.spread_amount, "spread amount")
        ensure_non_negative_decimal(self.slippage_amount, "slippage amount")
        ensure_non_negative_decimal(self.fee, "fill fee")
        ensure_utc(self.filled_at, "fill timestamp")
        with localcontext() as context:
            context.prec = 38
            calculated_notional = self.quantity * self.price
        if self.notional != calculated_notional:
            raise ValueError("fill notional must equal quantity multiplied by price")
        if not self.fee_asset:
            raise ValueError("fill fee asset must be non-empty")
        if not self.execution_model_version:
            raise ValueError("execution model version must be non-empty")
        if len(self.fill_checksum) != 32:
            raise ValueError("fill checksum must contain 32 bytes")
