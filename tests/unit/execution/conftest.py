"""Exact deterministic simulated-execution fixtures."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.intents import ApprovedTradeIntent, TradeSide
from app.domain.models.market_data import (
    BTC_USDT,
    CandleValidationStatus,
    CompletedCandle,
    InstrumentRules,
)
from app.domain.value_objects.identifiers import (
    CandleId,
    ConfigurationId,
    InstrumentRuleVersionId,
    IntentId,
    PortfolioId,
    RiskDecisionId,
)
from app.domain.value_objects.time import CandleInterval
from app.execution.simulator import SimulatedExecutionSimulator

SIGNAL_CLOSE = datetime(2024, 1, 1, 12, 15, tzinfo=UTC)
DUE_OPEN = SIGNAL_CLOSE
NEXT_CLOSE = datetime(2024, 1, 1, 12, 30, tzinfo=UTC)
CONFIGURATION_ID = ConfigurationId.from_string("10000000-0000-4000-8000-000000000001")
PORTFOLIO_ID = PortfolioId.from_string("20000000-0000-4000-8000-000000000001")
INTENT_ID = IntentId.from_string("92000000-0000-4000-8000-000000000001")
RISK_ID = RiskDecisionId.from_string("93000000-0000-4000-8000-000000000001")


def build_intent(
    *,
    side: TradeSide = TradeSide.BUY,
    quantity: Decimal = Decimal("1.23456"),
    intent_id: IntentId = INTENT_ID,
) -> ApprovedTradeIntent:
    """Build one immutable risk-approved intent."""
    return ApprovedTradeIntent(
        proposed_intent_id=intent_id,
        instrument=BTC_USDT,
        side=side,
        approved_quantity=quantity,
        configuration_id=CONFIGURATION_ID,
        approved_at=SIGNAL_CLOSE,
    )


def build_rules(
    *,
    quantity_step: Decimal = Decimal("0.001"),
    price_tick: Decimal = Decimal("0.01"),
    minimum_quantity: Decimal = Decimal("0.001"),
    minimum_notional: Decimal = Decimal("5"),
) -> InstrumentRules:
    """Build one exact public-filter version."""
    return InstrumentRules(
        version_id=InstrumentRuleVersionId.from_string(
            "60000000-0000-4000-8000-000000000001"
        ),
        instrument=BTC_USDT,
        minimum_quantity=minimum_quantity,
        quantity_step=quantity_step,
        price_tick=price_tick,
        minimum_notional=minimum_notional,
        effective_from=datetime(2023, 1, 1, tzinfo=UTC),
        observed_at=datetime(2023, 1, 1, tzinfo=UTC),
    )


def build_open(
    *,
    opening_timestamp: datetime = DUE_OPEN,
    reference_price: Decimal = Decimal("100.123"),
) -> ExecutableOpenEvent:
    """Build an open-only execution event."""
    return ExecutableOpenEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=opening_timestamp,
        executable_reference_open_price=reference_price,
        source_identity=f"BTCUSDT:15m:{opening_timestamp.isoformat()}",
        observation_timestamp=opening_timestamp,
    )


def build_completed_event() -> CompletedCandleEvent:
    """Build a complete close event that execution must reject."""
    return CompletedCandleEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        open_timestamp=DUE_OPEN,
        close_timestamp=NEXT_CLOSE,
        open=Decimal("99"),
        high=Decimal("9999"),
        low=Decimal("1"),
        close=Decimal("7777"),
        volume=Decimal("5555"),
        source_identity="complete-event",
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )


def build_completed_candle() -> CompletedCandle:
    """Build a complete candle object that execution must reject."""
    event = build_completed_event()
    return CompletedCandle(
        candle_id=CandleId.from_string("50000000-0000-4000-8000-000000000001"),
        instrument=event.instrument,
        interval=event.interval,
        open_timestamp=event.open_timestamp,
        close_timestamp=event.close_timestamp,
        open=event.open,
        high=event.high,
        low=event.low,
        close=event.close,
        volume=event.volume,
        source_identity=event.source_identity,
        closed=event.closed,
        validation_status=event.validation_status,
    )


@pytest.fixture
def simulator() -> SimulatedExecutionSimulator:
    return SimulatedExecutionSimulator()


@pytest.fixture
def assumptions() -> ExecutionAssumptions:
    return ExecutionAssumptions()


@pytest.fixture
def pending_order(simulator: SimulatedExecutionSimulator):  # type: ignore[no-untyped-def]
    return simulator.schedule_order(
        build_intent(),
        initial_risk_decision_id=RISK_ID,
        portfolio_id=PORTFOLIO_ID,
        signal_close_timestamp=SIGNAL_CLOSE,
    )


def resized_order(pending_order, *, quantity: Decimal):  # type: ignore[no-untyped-def]
    """Return an immutable test order with a changed requested quantity."""
    return replace(pending_order, requested_quantity=quantity)
