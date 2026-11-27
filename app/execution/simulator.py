"""Network-free deterministic complete-fill execution simulator."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal, localcontext
from hashlib import sha256

from app.application.ports.execution import ExecutionOutcome, ExecutionResult
from app.domain.events.executable_open import ExecutableOpenEvent, require_executable_open_event
from app.domain.models.configuration import ExecutionAssumptions, OperatingMode
from app.domain.models.intents import ApprovedTradeIntent
from app.domain.models.market_data import InstrumentRules
from app.domain.models.orders import Fill, OrderStatus, SimulatedOrder
from app.domain.value_objects.identifiers import PortfolioId, RiskDecisionId
from app.domain.value_objects.time import CandleInterval
from app.execution.pricing import calculate_execution_price, calculate_quote_fee
from app.execution.rationale_codes import ExecutionRationaleCode
from app.execution.rounding import DECIMAL_PRECISION, round_quantity_down
from app.execution.scheduling import (
    due_opening_timestamp,
    stable_client_order_id,
    stable_fill_id,
    stable_order_id,
)

EXECUTION_MODEL_VERSION = "1.0.0"
DEFAULT_EXECUTION_ASSUMPTIONS = ExecutionAssumptions()


class SimulatedExecutionSimulator:
    """Create and execute idempotent simulated market orders."""

    def schedule_order(
        self,
        intent: ApprovedTradeIntent,
        *,
        initial_risk_decision_id: RiskDecisionId,
        portfolio_id: PortfolioId,
        signal_close_timestamp: datetime,
        interval: CandleInterval = CandleInterval.FIFTEEN_MINUTES,
        assumptions: ExecutionAssumptions = DEFAULT_EXECUTION_ASSUMPTIONS,
        simulation_mode: OperatingMode = OperatingMode.BACKTEST,
    ) -> SimulatedOrder:
        """Create the same immutable pending order on every replay."""
        if not isinstance(intent, ApprovedTradeIntent):
            raise TypeError("an ApprovedTradeIntent is required")
        due_at = due_opening_timestamp(
            signal_close_timestamp=signal_close_timestamp,
            interval=interval,
            delay=assumptions.execution_delay_intervals,
        )
        return SimulatedOrder(
            order_id=stable_order_id(intent.proposed_intent_id),
            approved_intent_id=intent.proposed_intent_id,
            initial_risk_decision_id=initial_risk_decision_id,
            client_order_id=stable_client_order_id(intent.proposed_intent_id),
            configuration_id=intent.configuration_id,
            portfolio_id=portfolio_id,
            instrument=intent.instrument,
            side=intent.side,
            requested_quantity=intent.approved_quantity,
            due_opening_timestamp=due_at,
            simulation_mode=simulation_mode,
            fee_rate=assumptions.fee_rate,
            spread_rate=assumptions.total_spread_rate,
            slippage_rate=assumptions.adverse_slippage_rate,
            created_at=intent.approved_at,
            status_updated_at=intent.approved_at,
        )

    def execute_due_order(
        self,
        order: SimulatedOrder,
        executable_open: ExecutableOpenEvent,
        assumptions: ExecutionAssumptions,
        instrument_rules: InstrumentRules,
        final_risk_decision_id: RiskDecisionId | None = None,
    ) -> ExecutionResult:
        """Use only the exact due open and produce one fill or no fill."""
        event = require_executable_open_event(executable_open)
        if order.status not in {OrderStatus.PENDING, OrderStatus.DUE}:
            return self._failed(order, event, ExecutionRationaleCode.FAIL_INVALID_ORDER_STATUS)
        if event.instrument != order.instrument or instrument_rules.instrument != order.instrument:
            return self._failed(order, event, ExecutionRationaleCode.FAIL_INSTRUMENT_MISMATCH)
        if (
            assumptions.fee_rate != order.fee_rate
            or assumptions.total_spread_rate != order.spread_rate
            or assumptions.adverse_slippage_rate != order.slippage_rate
        ):
            return self._failed(order, event, ExecutionRationaleCode.FAIL_ASSUMPTION_MISMATCH)
        if event.opening_timestamp < order.due_opening_timestamp:
            return self._rejected(order, event, ExecutionRationaleCode.REJECT_NOT_DUE)
        if event.opening_timestamp > order.due_opening_timestamp:
            return self._failed(order, event, ExecutionRationaleCode.FAIL_MISSED_DUE_OPEN)
        quantity = round_quantity_down(order.requested_quantity, instrument_rules.quantity_step)
        if quantity < instrument_rules.minimum_quantity or quantity <= Decimal(0):
            return self._rejected(
                order,
                event,
                ExecutionRationaleCode.REJECT_MINIMUM_QUANTITY,
            )
        pricing = calculate_execution_price(
            reference_price=event.executable_reference_open_price,
            side=order.side,
            assumptions=assumptions,
            price_tick=instrument_rules.price_tick,
        )
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            notional = quantity * pricing.fill_price
        if notional < instrument_rules.minimum_notional:
            return self._rejected(
                order,
                event,
                ExecutionRationaleCode.REJECT_MINIMUM_NOTIONAL,
            )

        fee = calculate_quote_fee(
            quantity=quantity,
            fill_price=pricing.fill_price,
            fee_rate=assumptions.fee_rate,
        )
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            spread_amount = quantity * pricing.unit_spread_adjustment
            slippage_amount = quantity * pricing.unit_slippage_adjustment
        risk_id = final_risk_decision_id or order.initial_risk_decision_id
        completed_order = replace(
            order,
            status=OrderStatus.FILLED,
            final_risk_decision_id=risk_id,
            final_quantity=quantity,
            status_updated_at=event.observation_timestamp,
        )
        fill_checksum = _fill_checksum(
            order=completed_order,
            event=event,
            quantity=quantity,
            price=pricing.fill_price,
            fee=fee,
        )
        fill = Fill(
            fill_id=stable_fill_id(order.order_id),
            order_id=order.order_id,
            configuration_id=order.configuration_id,
            instrument=order.instrument,
            side=order.side,
            quantity=quantity,
            reference_open_price=pricing.reference_price,
            unrounded_price=pricing.unrounded_fill_price,
            price=pricing.fill_price,
            notional=notional,
            spread_amount=spread_amount,
            slippage_amount=slippage_amount,
            fee=fee,
            fee_asset=order.instrument.quote_asset,
            filled_at=event.opening_timestamp,
            execution_model_version=EXECUTION_MODEL_VERSION,
            fill_checksum=fill_checksum,
        )
        return ExecutionResult(
            order=completed_order,
            outcome=ExecutionOutcome.FILLED,
            rationale_codes=(ExecutionRationaleCode.FILL_COMPLETE.value,),
            fill=fill,
            failure_code=None,
        )

    @staticmethod
    def _rejected(
        order: SimulatedOrder,
        event: ExecutableOpenEvent,
        code: ExecutionRationaleCode,
    ) -> ExecutionResult:
        rejected = replace(
            order,
            status=OrderStatus.REJECTED,
            status_updated_at=event.observation_timestamp,
            failure_summary=code.value,
        )
        return ExecutionResult(
            order=rejected,
            outcome=ExecutionOutcome.REJECTED,
            rationale_codes=(code.value,),
            fill=None,
            failure_code=None,
        )

    @staticmethod
    def _failed(
        order: SimulatedOrder,
        event: ExecutableOpenEvent,
        code: ExecutionRationaleCode,
    ) -> ExecutionResult:
        failed = replace(
            order,
            status=OrderStatus.FAILED,
            failure_code=code.value,
            failure_summary=code.value,
            status_updated_at=event.observation_timestamp,
        )
        return ExecutionResult(
            order=failed,
            outcome=ExecutionOutcome.FAILED,
            rationale_codes=(code.value,),
            fill=None,
            failure_code=code.value,
        )


def _fill_checksum(
    *,
    order: SimulatedOrder,
    event: ExecutableOpenEvent,
    quantity: Decimal,
    price: Decimal,
    fee: Decimal,
) -> bytes:
    values = (
        EXECUTION_MODEL_VERSION,
        str(order.order_id),
        event.source_identity,
        event.opening_timestamp.isoformat(),
        format(event.executable_reference_open_price, "f"),
        format(quantity, "f"),
        format(price, "f"),
        format(fee, "f"),
    )
    return sha256("\x1f".join(values).encode("utf-8")).digest()
