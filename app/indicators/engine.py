"""Deterministic indicator engine restricted to completed-candle boundaries."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import (
    CompletedCandle,
    IndicatorSnapshot,
    InstrumentId,
)
from app.indicators.atr import update_atr
from app.indicators.ema import update_ema
from app.indicators.state import (
    IndicatorContinuityStatus,
    IndicatorSettings,
    InstrumentIndicatorState,
)
from app.indicators.volume import update_previous_volume_average
from app.indicators.vwap import update_vwap

type CompletedCandleInput = CompletedCandleEvent | CompletedCandle


class IndicatorEngine:
    """Maintain deterministic per-instrument state from completed candles only."""

    def __init__(self, settings: IndicatorSettings | None = None) -> None:
        self._settings = settings or IndicatorSettings()
        self._context = Context(
            prec=self._settings.decimal_precision,
            rounding=ROUND_HALF_EVEN,
        )
        self._quantum = Decimal(1).scaleb(-self._settings.indicator_scale)
        self._states: dict[InstrumentId, InstrumentIndicatorState] = {}

    def update(self, event: CompletedCandleInput) -> IndicatorSnapshot:
        """Consume one validated close boundary, rejecting every other object type."""
        candle = _require_completed_input(event)
        state = self._states.get(candle.instrument)
        if state is None:
            state = InstrumentIndicatorState.initial(
                candle.instrument,
                candle.interval,
                self._settings,
            )
        elif state.interval is not candle.interval:
            raise ValueError("indicator interval cannot change within instrument state")

        if state.continuity_status in {
            IndicatorContinuityStatus.GAP,
            IndicatorContinuityStatus.OUT_OF_ORDER,
        }:
            return _unavailable_snapshot(candle, continuous=False)

        if state.last_open_timestamp is not None:
            expected = state.last_open_timestamp + state.interval.duration
            if candle.open_timestamp != expected:
                continuity = (
                    IndicatorContinuityStatus.GAP
                    if candle.open_timestamp > expected
                    else IndicatorContinuityStatus.OUT_OF_ORDER
                )
                invalid = replace(
                    state,
                    continuity_status=continuity,
                    invalidated_at=candle.open_timestamp,
                    expected_next_open=expected,
                )
                self._states[candle.instrument] = invalid
                return _unavailable_snapshot(candle, continuous=False)

        with localcontext(self._context):
            vwap_state, daily_vwap = update_vwap(
                state.vwap,
                open_timestamp=candle.open_timestamp,
                high=candle.high,
                low=candle.low,
                close=candle.close,
                volume=candle.volume,
            )
            fast_state, ema_fast = update_ema(state.ema_fast, candle.close)
            slow_state, ema_slow = update_ema(state.ema_slow, candle.close)
            volume_state, previous_volume_average = update_previous_volume_average(
                state.volume,
                candle.volume,
            )
            atr_state, atr = update_atr(
                state.atr,
                high=candle.high,
                low=candle.low,
                close=candle.close,
            )

            updated = replace(
                state,
                vwap=vwap_state,
                ema_fast=fast_state,
                ema_slow=slow_state,
                volume=volume_state,
                atr=atr_state,
                last_open_timestamp=candle.open_timestamp,
                processed_candles=state.processed_candles + 1,
                continuity_status=IndicatorContinuityStatus.CONTINUOUS,
                invalidated_at=None,
                expected_next_open=candle.open_timestamp + candle.interval.duration,
            )
            self._states[candle.instrument] = updated

            visible_vwap = daily_vwap if vwap_state.session_complete else None

            snapshot = IndicatorSnapshot(
                instrument=candle.instrument,
                signal_candle_open_timestamp=candle.open_timestamp,
                daily_vwap=self._quantise(visible_vwap),
                ema_9=self._quantise(ema_fast),
                previous_ema_9=self._quantise(fast_state.previous_value),
                ema_21=self._quantise(ema_slow),
                previous_ema_21=self._quantise(slow_state.previous_value),
                previous_volume_average_20=self._quantise(previous_volume_average),
                atr_14=self._quantise(atr),
                ready=(
                    updated.continuity_status is IndicatorContinuityStatus.CONTINUOUS
                    and vwap_state.session_complete
                    and visible_vwap is not None
                    and ema_fast is not None
                    and fast_state.previous_value is not None
                    and ema_slow is not None
                    and previous_volume_average is not None
                    and atr is not None
                ),
                continuous=True,
            )
        return snapshot

    def rebuild(
        self,
        instrument: InstrumentId,
        history: Iterable[CompletedCandleInput],
    ) -> tuple[IndicatorSnapshot, ...]:
        """Discard state and replay one continuous validated history deterministically."""
        self.reset(instrument)
        snapshots: list[IndicatorSnapshot] = []
        for event in history:
            candle = _require_completed_input(event)
            if candle.instrument != instrument:
                raise ValueError("rebuild history must contain exactly one instrument")
            snapshots.append(self.update(candle))
        return tuple(snapshots)

    def reset(self, instrument: InstrumentId) -> None:
        """Discard invalid or warmed state before an explicit history rebuild."""
        if not isinstance(instrument, InstrumentId):
            raise TypeError("instrument must be an InstrumentId")
        self._states.pop(instrument, None)

    def state(self, instrument: InstrumentId) -> InstrumentIndicatorState | None:
        """Return immutable state for diagnostics and deterministic recovery tests."""
        return self._states.get(instrument)

    def state_checksum(self, instrument: InstrumentId) -> bytes:
        """Return the reproducible checksum of existing instrument state."""
        state = self._states.get(instrument)
        if state is None:
            raise KeyError(f"no indicator state for {instrument}")
        return state.checksum()

    def _quantise(self, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return value.quantize(self._quantum)


def _require_completed_input(value: object) -> CompletedCandleInput:
    if isinstance(value, CompletedCandleEvent | CompletedCandle):
        return value
    raise TypeError("indicator engine requires CompletedCandleEvent or CompletedCandle")


def _unavailable_snapshot(
    candle: CompletedCandleInput,
    *,
    continuous: bool,
) -> IndicatorSnapshot:
    return IndicatorSnapshot(
        instrument=candle.instrument,
        signal_candle_open_timestamp=candle.open_timestamp,
        daily_vwap=None,
        ema_9=None,
        previous_ema_9=None,
        ema_21=None,
        previous_ema_21=None,
        previous_volume_average_20=None,
        atr_14=None,
        ready=False,
        continuous=continuous,
    )
