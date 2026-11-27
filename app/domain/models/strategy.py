"""Pure completed-candle strategy decision context."""

from dataclasses import dataclass
from datetime import datetime

from app.domain.events.completed_candle import (
    CompletedCandleEvent,
    require_completed_candle_event,
)
from app.domain.models.market_data import DataQualityStatus, IndicatorSnapshot
from app.domain.models.portfolio import Position, PositionStatus
from app.domain.models.state import KillSwitchStatus
from app.domain.value_objects.identifiers import ConfigurationId, RunId, SessionId
from app.domain.value_objects.time import CandleInterval, ensure_utc


@dataclass(frozen=True, slots=True)
class DecisionDataQuality:
    """Explicit entry-eligibility facts supplied by orchestration."""

    status: DataQualityStatus
    fresh: bool
    continuous: bool
    chronological: bool
    new_candle: bool
    current_session_complete: bool
    warmed_up: bool

    def __post_init__(self) -> None:
        values = (
            self.fresh,
            self.continuous,
            self.chronological,
            self.new_candle,
            self.current_session_complete,
            self.warmed_up,
        )
        if any(not isinstance(value, bool) for value in values):
            raise TypeError("decision data-quality flags must be Boolean")


@dataclass(frozen=True, slots=True)
class StrategyDecisionContext:
    """Immutable strategy input derived from one completed candle boundary."""

    context_id: RunId | SessionId
    configuration_id: ConfigurationId
    candle_event: CompletedCandleEvent
    indicators: IndicatorSnapshot
    data_quality: DecisionDataQuality
    open_position: Position | None
    pending_entry_exists: bool
    pending_exit_exists: bool
    kill_switch_status: KillSwitchStatus
    evaluated_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.context_id, RunId | SessionId):
            raise TypeError("context_id must be a RunId or SessionId")
        if not isinstance(self.configuration_id, ConfigurationId):
            raise TypeError("configuration_id must be a ConfigurationId")
        require_completed_candle_event(self.candle_event)
        if self.candle_event.interval is not CandleInterval.FIFTEEN_MINUTES:
            raise ValueError("version-one strategy requires 15-minute candles")
        if (
            self.candle_event.instrument != self.indicators.instrument
            or self.candle_event.open_timestamp
            != self.indicators.signal_candle_open_timestamp
        ):
            raise ValueError("strategy candle and indicators must share one boundary")
        if self.open_position is not None:
            if (
                self.open_position.instrument != self.candle_event.instrument
                or self.open_position.status is not PositionStatus.OPEN
            ):
                raise ValueError("strategy context position must be open for the instrument")
            if self.open_position.fixed_stop_price > self.open_position.average_entry_price:
                raise ValueError("long position stop must not exceed entry price")
            if self.open_position.fixed_target_price < self.open_position.average_entry_price:
                raise ValueError("long position target must not be below entry price")
        if not isinstance(self.pending_entry_exists, bool):
            raise TypeError("pending-entry state must be Boolean")
        if not isinstance(self.pending_exit_exists, bool):
            raise TypeError("pending-exit state must be Boolean")
        if not isinstance(self.kill_switch_status, KillSwitchStatus):
            raise TypeError("kill-switch status must use KillSwitchStatus")
        ensure_utc(self.evaluated_at, "strategy evaluation timestamp")
        if self.evaluated_at < self.candle_event.close_timestamp:
            raise ValueError("strategy evaluation cannot precede candle close")
