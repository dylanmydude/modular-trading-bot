"""Exact portfolio accounting fixtures."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.configuration import StopParameters
from app.domain.models.intents import TradeSide
from app.domain.models.market_data import BTC_USDT, CandleValidationStatus
from app.domain.models.orders import Fill
from app.domain.value_objects.identifiers import (
    AuditEventId,
    ConfigurationId,
    CorrelationId,
    FillId,
    OrderId,
    PortfolioId,
    RunId,
)
from app.domain.value_objects.time import CandleInterval

PORTFOLIO_ID = PortfolioId.from_string("20000000-0000-4000-8000-000000000001")
DEFAULT_TEST_STOP_PARAMETERS = StopParameters(
    atr_multiple=Decimal("1.5"),
    reward_to_risk_multiple=Decimal("2.0"),
)
CONFIGURATION_ID = ConfigurationId.from_string("10000000-0000-4000-8000-000000000001")
RUN_ID = RunId.from_string("40000000-0000-4000-8000-000000000001")
AUDIT_ID = AuditEventId.from_string("a1000000-0000-4000-8000-000000000001")
CORRELATION_ID = CorrelationId.from_string("a2000000-0000-4000-8000-000000000001")
ENTRY_AT = datetime(2024, 1, 1, 8, 0, tzinfo=UTC)


def build_fill(
    *,
    side: TradeSide = TradeSide.BUY,
    price: Decimal = Decimal("100"),
    quantity: Decimal = Decimal("1"),
    fee: Decimal = Decimal("0.10"),
    filled_at: datetime = ENTRY_AT,
) -> Fill:
    """Build one exact complete fill without an execution dependency."""
    is_buy = side is TradeSide.BUY
    return Fill(
        fill_id=FillId.from_string(
            "95000000-0000-4000-8000-000000000001"
            if is_buy
            else "95000000-0000-4000-8000-000000000002"
        ),
        order_id=OrderId.from_string(
            "94000000-0000-4000-8000-000000000001"
            if is_buy
            else "94000000-0000-4000-8000-000000000002"
        ),
        configuration_id=CONFIGURATION_ID,
        instrument=BTC_USDT,
        side=side,
        quantity=quantity,
        reference_open_price=price,
        unrounded_price=price,
        price=price,
        notional=price * quantity,
        spread_amount=Decimal(0),
        slippage_amount=Decimal(0),
        fee=fee,
        fee_asset="USDT",
        filled_at=filled_at,
        execution_model_version="1.0.0",
        fill_checksum=(b"b" if is_buy else b"s") * 32,
    )


def holding_candle(number: int) -> CompletedCandleEvent:
    """Build the numbered completed candle beginning at the entry open."""
    opening = ENTRY_AT + timedelta(minutes=15 * (number - 1))
    return CompletedCandleEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        open_timestamp=opening,
        close_timestamp=opening + timedelta(minutes=15),
        open=Decimal("100"),
        high=Decimal("101"),
        low=Decimal("99"),
        close=Decimal("100.5"),
        volume=Decimal("10"),
        source_identity=f"holding-{number}",
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )
