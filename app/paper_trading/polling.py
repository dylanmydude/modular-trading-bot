"""Deterministic public-REST polling around UTC quarter-hour boundaries."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.application.ports.clock import Clock
from app.application.ports.market_data import MarketDataProvider
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.time import CandleInterval, ensure_utc

DEFAULT_FRESHNESS_TOLERANCE = timedelta(seconds=60)
DEFAULT_PRIMARY_POLL_DELAY = timedelta(seconds=2)
DEFAULT_RETRY_INTERVAL = timedelta(seconds=15)

CloseObserver = Callable[[CompletedCandleEvent, bool], None]
OpenObserver = Callable[[ExecutableOpenEvent, bool], None]
MissingObserver = Callable[[InstrumentId, datetime, str], None]
WaitUntil = Callable[[datetime], None]


@dataclass(frozen=True, slots=True)
class PaperBoundarySchedule:
    """Exact close/open timestamps and bounded polling window."""

    boundary: datetime
    completed_candle_open: datetime
    primary_poll_at: datetime
    freshness_deadline: datetime


@dataclass(frozen=True, slots=True)
class BoundaryPollResult:
    """Observed close/open values and explicit missing/stale outcome."""

    schedule: PaperBoundarySchedule
    completed_closes: tuple[CompletedCandleEvent, ...]
    executable_opens: tuple[ExecutableOpenEvent, ...]
    missing_close_instruments: tuple[InstrumentId, ...]
    missing_open_instruments: tuple[InstrumentId, ...]
    stale: bool


def quarter_hour_floor(value: datetime) -> datetime:
    """Return the aligned UTC 15-minute opening containing an instant."""
    checked = ensure_utc(value, "paper scheduling time")
    return checked.replace(
        minute=checked.minute - checked.minute % 15,
        second=0,
        microsecond=0,
    )


def next_quarter_hour(value: datetime) -> datetime:
    """Return the first quarter-hour boundary strictly after an instant."""
    return quarter_hour_floor(value) + CandleInterval.FIFTEEN_MINUTES.duration


def boundary_schedule(
    boundary: datetime,
    *,
    freshness_tolerance: timedelta = DEFAULT_FRESHNESS_TOLERANCE,
    primary_poll_delay: timedelta = DEFAULT_PRIMARY_POLL_DELAY,
) -> PaperBoundarySchedule:
    checked = ensure_utc(boundary, "paper boundary")
    if checked != quarter_hour_floor(checked):
        raise ValueError("paper boundary must align to a UTC quarter hour")
    if freshness_tolerance <= timedelta(0) or primary_poll_delay < timedelta(0):
        raise ValueError("paper polling durations are invalid")
    return PaperBoundarySchedule(
        boundary=checked,
        completed_candle_open=(
            checked - CandleInterval.FIFTEEN_MINUTES.duration
        ),
        primary_poll_at=checked + primary_poll_delay,
        freshness_deadline=checked + freshness_tolerance,
    )


class PaperBoundaryPoller:
    """Observe completed closes and next opens through separate REST operations."""

    def __init__(
        self,
        *,
        market_data: MarketDataProvider,
        clock: Clock,
        wait_until: WaitUntil,
        freshness_tolerance: timedelta = DEFAULT_FRESHNESS_TOLERANCE,
        primary_poll_delay: timedelta = DEFAULT_PRIMARY_POLL_DELAY,
        retry_interval: timedelta = DEFAULT_RETRY_INTERVAL,
    ) -> None:
        if retry_interval <= timedelta(0) or retry_interval > timedelta(seconds=15):
            raise ValueError("paper retry interval must be in (0, 15] seconds")
        self._market_data = market_data
        self._clock = clock
        self._wait_until = wait_until
        self._freshness = freshness_tolerance
        self._primary_delay = primary_poll_delay
        self._retry = retry_interval

    def poll(
        self,
        *,
        boundary: datetime,
        instruments: tuple[InstrumentId, ...],
        on_close: CloseObserver,
        on_open: OpenObserver,
        on_missing: MissingObserver,
    ) -> BoundaryPollResult:
        """Poll until every value is observed or the freshness window expires."""
        if not instruments or tuple(sorted(instruments, key=str)) != instruments:
            raise ValueError("paper instruments must use non-empty canonical order")
        schedule = boundary_schedule(
            boundary,
            freshness_tolerance=self._freshness,
            primary_poll_delay=self._primary_delay,
        )
        self._wait_until(schedule.primary_poll_at)
        closes: dict[InstrumentId, CompletedCandleEvent] = {}
        opens: dict[InstrumentId, ExecutableOpenEvent] = {}
        while True:
            for instrument in instruments:
                if instrument not in closes:
                    close = self._market_data.get_completed_candle_event(
                        instrument,
                        CandleInterval.FIFTEEN_MINUTES,
                        schedule.completed_candle_open,
                    )
                    if close is not None:
                        self._validate_close(close, instrument, schedule)
                        fresh = self._clock.now() <= schedule.freshness_deadline
                        on_close(close, fresh)
                        closes[instrument] = close
                if instrument not in opens:
                    opening = self._market_data.observe_executable_open(
                        instrument,
                        CandleInterval.FIFTEEN_MINUTES,
                        schedule.boundary,
                    )
                    if opening is not None:
                        self._validate_open(opening, instrument, schedule)
                        fresh = opening.observation_timestamp <= schedule.freshness_deadline
                        on_open(opening, fresh)
                        opens[instrument] = opening
            if len(closes) == len(instruments) and len(opens) == len(instruments):
                break
            now = self._clock.now()
            if now >= schedule.freshness_deadline:
                break
            self._wait_until(min(now + self._retry, schedule.freshness_deadline))

        missing_closes = tuple(item for item in instruments if item not in closes)
        missing_opens = tuple(item for item in instruments if item not in opens)
        for instrument in missing_closes:
            on_missing(instrument, schedule.completed_candle_open, "CLOSE")
        for instrument in missing_opens:
            on_missing(instrument, schedule.boundary, "OPEN")
        return BoundaryPollResult(
            schedule=schedule,
            completed_closes=tuple(closes[item] for item in instruments if item in closes),
            executable_opens=tuple(opens[item] for item in instruments if item in opens),
            missing_close_instruments=missing_closes,
            missing_open_instruments=missing_opens,
            stale=bool(missing_closes or missing_opens) or (
                self._clock.now() > schedule.freshness_deadline
            ),
        )

    @staticmethod
    def _validate_close(
        event: CompletedCandleEvent,
        instrument: InstrumentId,
        schedule: PaperBoundarySchedule,
    ) -> None:
        if (
            event.instrument != instrument
            or event.open_timestamp != schedule.completed_candle_open
            or event.close_timestamp != schedule.boundary
        ):
            raise ValueError("completed candle does not match the polled boundary")

    @staticmethod
    def _validate_open(
        event: ExecutableOpenEvent,
        instrument: InstrumentId,
        schedule: PaperBoundarySchedule,
    ) -> None:
        if event.instrument != instrument or event.opening_timestamp != schedule.boundary:
            raise ValueError("executable open does not match the polled boundary")


__all__ = [
    "DEFAULT_FRESHNESS_TOLERANCE",
    "DEFAULT_PRIMARY_POLL_DELAY",
    "DEFAULT_RETRY_INTERVAL",
    "BoundaryPollResult",
    "PaperBoundaryPoller",
    "PaperBoundarySchedule",
    "boundary_schedule",
    "next_quarter_hour",
    "quarter_hour_floor",
]
