from dataclasses import fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import (
    BTC_USDT,
    CandlePage,
    CandleValidationStatus,
    InstrumentId,
    InstrumentRules,
)
from app.domain.value_objects.time import CandleInterval
from app.paper_trading.polling import (
    DEFAULT_FRESHNESS_TOLERANCE,
    PaperBoundaryPoller,
    boundary_schedule,
    next_quarter_hour,
    quarter_hour_floor,
)

BOUNDARY = datetime(2024, 1, 1, 12, 15, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.current = now
        self.waits: list[datetime] = []

    def now(self) -> datetime:
        return self.current

    def advance_to(self, event_time: datetime) -> None:
        if event_time < self.current:
            raise ValueError("clock cannot move backwards")
        self.current = event_time

    def wait_until(self, event_time: datetime) -> None:
        self.waits.append(event_time)
        self.advance_to(event_time)


class FixtureProvider:
    def __init__(
        self,
        *,
        clock: FakeClock,
        close_available: bool = True,
        open_available: bool = True,
    ) -> None:
        self.clock = clock
        self.close_available = close_available
        self.open_available = open_available
        self.calls: list[str] = []

    def get_completed_candle_event(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_open_timestamp: datetime,
    ) -> CompletedCandleEvent | None:
        self.calls.append("CLOSE")
        if not self.close_available:
            return None
        return completed_close(instrument, expected_open_timestamp)

    def observe_executable_open(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_opening_timestamp: datetime,
    ) -> ExecutableOpenEvent | None:
        self.calls.append("OPEN")
        if not self.open_available:
            return None
        return ExecutableOpenEvent(
            instrument=instrument,
            interval=interval,
            opening_timestamp=expected_opening_timestamp,
            executable_reference_open_price=Decimal("101"),
            source_identity="BINANCE:BTCUSDT:15m:1704111300000",
            observation_timestamp=self.clock.now(),
        )

    def get_completed_candles(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> CandlePage:
        raise AssertionError("paper polling must not request historical pages")

    def get_instrument_rules(self, instrument: InstrumentId) -> InstrumentRules:
        raise AssertionError("paper boundary polling must not fetch rules")


def completed_close(
    instrument: InstrumentId = BTC_USDT,
    opening: datetime = BOUNDARY - timedelta(minutes=15),
) -> CompletedCandleEvent:
    return CompletedCandleEvent(
        instrument=instrument,
        interval=CandleInterval.FIFTEEN_MINUTES,
        open_timestamp=opening,
        close_timestamp=opening + timedelta(minutes=15),
        open=Decimal("100"),
        high=Decimal("102"),
        low=Decimal("99"),
        close=Decimal("101"),
        volume=Decimal("10"),
        source_identity="BINANCE:BTCUSDT:15m:1704110400000",
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )


def test_quarter_hour_schedule_and_default_freshness() -> None:
    instant = datetime(2024, 1, 1, 12, 7, 42, tzinfo=UTC)
    assert quarter_hour_floor(instant) == datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    assert next_quarter_hour(instant) == BOUNDARY
    schedule = boundary_schedule(BOUNDARY)
    assert schedule.completed_candle_open == BOUNDARY - timedelta(minutes=15)
    assert schedule.primary_poll_at == BOUNDARY + timedelta(seconds=2)
    assert schedule.freshness_deadline == BOUNDARY + DEFAULT_FRESHNESS_TOLERANCE


def test_completed_close_and_open_are_confirmed_separately() -> None:
    clock = FakeClock(BOUNDARY)
    provider = FixtureProvider(clock=clock)
    closes: list[CompletedCandleEvent] = []
    opens: list[ExecutableOpenEvent] = []
    missing: list[str] = []
    result = PaperBoundaryPoller(
        market_data=provider,
        clock=clock,
        wait_until=clock.wait_until,
    ).poll(
        boundary=BOUNDARY,
        instruments=(BTC_USDT,),
        on_close=lambda event, _fresh: closes.append(event),
        on_open=lambda event, _fresh: opens.append(event),
        on_missing=lambda _instrument, _opening, phase: missing.append(phase),
    )
    assert provider.calls == ["CLOSE", "OPEN"]
    assert closes[0].close_timestamp == opens[0].opening_timestamp == BOUNDARY
    assert closes[0].open_timestamp < opens[0].opening_timestamp
    assert not result.stale
    assert not missing


def test_missing_values_retry_until_exact_sixty_second_deadline() -> None:
    clock = FakeClock(BOUNDARY)
    provider = FixtureProvider(
        clock=clock,
        close_available=False,
        open_available=False,
    )
    missing: list[str] = []
    result = PaperBoundaryPoller(
        market_data=provider,
        clock=clock,
        wait_until=clock.wait_until,
    ).poll(
        boundary=BOUNDARY,
        instruments=(BTC_USDT,),
        on_close=lambda _event, _fresh: None,
        on_open=lambda _event, _fresh: None,
        on_missing=lambda _instrument, _opening, phase: missing.append(phase),
    )
    assert clock.current == BOUNDARY + timedelta(seconds=60)
    assert clock.waits[0] == BOUNDARY + timedelta(seconds=2)
    assert all(
        later - earlier <= timedelta(seconds=15)
        for earlier, later in zip(clock.waits, clock.waits[1:], strict=False)
    )
    assert result.stale
    assert missing == ["CLOSE", "OPEN"]


def test_executable_open_has_no_future_candle_fields() -> None:
    allowed = {
        "instrument",
        "interval",
        "opening_timestamp",
        "executable_reference_open_price",
        "source_identity",
        "observation_timestamp",
    }
    assert {field.name for field in fields(ExecutableOpenEvent)} == allowed
    assert allowed.isdisjoint({"high", "low", "close", "volume"})
