"""Deterministic exact-Decimal strategy context builders."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import (
    BTC_USDT,
    CandleValidationStatus,
    DataQualityStatus,
    IndicatorSnapshot,
)
from app.domain.models.portfolio import Position, PositionStatus
from app.domain.models.state import KillSwitchStatus
from app.domain.models.strategy import DecisionDataQuality, StrategyDecisionContext
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    FillId,
    PortfolioId,
    PositionId,
    RunId,
)
from app.domain.value_objects.time import CandleInterval

DEFAULT_OPEN_TIMESTAMP = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
RUN_ID = RunId.from_string("10000000-0000-4000-8000-000000000001")
CONFIGURATION_ID = ConfigurationId.from_string("20000000-0000-4000-8000-000000000001")
PORTFOLIO_ID = PortfolioId.from_string("30000000-0000-4000-8000-000000000001")
POSITION_ID = PositionId.from_string("40000000-0000-4000-8000-000000000001")
FILL_ID = FillId.from_string("50000000-0000-4000-8000-000000000001")


def build_position(
    *,
    completed_holding_candles: int = 1,
    stop_price: Decimal = Decimal("97"),
    target_price: Decimal = Decimal("110"),
    entry_price: Decimal = Decimal("100"),
    last_counted_candle_open_timestamp: datetime | None = DEFAULT_OPEN_TIMESTAMP,
) -> Position:
    """Build one restored, fill-derived open long position."""
    return Position(
        position_id=POSITION_ID,
        portfolio_id=PORTFOLIO_ID,
        instrument=BTC_USDT,
        entry_fill_id=FILL_ID,
        quantity=Decimal("0.1"),
        average_entry_price=entry_price,
        fixed_stop_price=stop_price,
        fixed_target_price=target_price,
        completed_holding_candles=completed_holding_candles,
        last_counted_candle_open_timestamp=last_counted_candle_open_timestamp,
        opened_at=DEFAULT_OPEN_TIMESTAMP - timedelta(hours=1),
        closed_at=None,
        realised_profit_and_loss=Decimal("0"),
        unrealised_profit_and_loss=Decimal("0"),
        status=PositionStatus.OPEN,
    )


def build_context(
    *,
    open_timestamp: datetime = DEFAULT_OPEN_TIMESTAMP,
    close: Decimal = Decimal("107"),
    high: Decimal | None = None,
    low: Decimal | None = None,
    volume: Decimal = Decimal("150"),
    daily_vwap: Decimal | None = Decimal("105"),
    ema_9: Decimal | None = Decimal("106"),
    previous_ema_9: Decimal | None = Decimal("105.5"),
    ema_21: Decimal | None = Decimal("104.8"),
    previous_ema_21: Decimal | None = Decimal("104.7"),
    previous_volume_average_20: Decimal | None = Decimal("100"),
    atr_14: Decimal | None = Decimal("2"),
    indicator_ready: bool = True,
    indicator_continuous: bool = True,
    data_status: DataQualityStatus = DataQualityStatus.FRESH_CONTINUOUS,
    fresh: bool = True,
    continuous: bool = True,
    chronological: bool = True,
    new_candle: bool = True,
    current_session_complete: bool = True,
    warmed_up: bool = True,
    position: Position | None = None,
    pending_entry: bool = False,
    pending_exit: bool = False,
    kill_switch_status: KillSwitchStatus = KillSwitchStatus.INACTIVE,
) -> StrategyDecisionContext:
    """Build a context whose default values satisfy every entry predicate."""
    actual_high = max(close, Decimal("108")) if high is None else high
    actual_low = min(close, Decimal("104")) if low is None else low
    event = CompletedCandleEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        open_timestamp=open_timestamp,
        close_timestamp=open_timestamp + timedelta(minutes=15),
        open=close,
        high=actual_high,
        low=actual_low,
        close=close,
        volume=volume,
        source_identity=f"strategy-fixture:{open_timestamp.isoformat()}",
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )
    indicators = IndicatorSnapshot(
        instrument=BTC_USDT,
        signal_candle_open_timestamp=open_timestamp,
        daily_vwap=daily_vwap,
        ema_9=ema_9,
        previous_ema_9=previous_ema_9,
        ema_21=ema_21,
        previous_ema_21=previous_ema_21,
        previous_volume_average_20=previous_volume_average_20,
        atr_14=atr_14,
        ready=indicator_ready,
        continuous=indicator_continuous,
    )
    quality = DecisionDataQuality(
        status=data_status,
        fresh=fresh,
        continuous=continuous,
        chronological=chronological,
        new_candle=new_candle,
        current_session_complete=current_session_complete,
        warmed_up=warmed_up,
    )
    return StrategyDecisionContext(
        context_id=RUN_ID,
        configuration_id=CONFIGURATION_ID,
        candle_event=event,
        indicators=indicators,
        data_quality=quality,
        open_position=position,
        pending_entry_exists=pending_entry,
        pending_exit_exists=pending_exit,
        kill_switch_status=kill_switch_status,
        evaluated_at=event.close_timestamp,
    )
