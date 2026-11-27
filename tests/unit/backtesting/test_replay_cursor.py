"""Open-only projection, ordering and sealed-gap tests."""

from dataclasses import fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

import pytest

from app.backtesting.replay_cursor import (
    CompletedCloseProjection,
    ExecutableOpenProjection,
    ReplayContinuityError,
    SealedReplayCursor,
    SealedReplayDataset,
)
from app.backtesting.simulated_clock import SimulatedClock
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import (
    BTC_USDT,
    ETH_USDT,
    CandleValidationStatus,
    InstrumentId,
)
from app.domain.value_objects.identifiers import CandleId, DatasetId
from app.domain.value_objects.time import CandleInterval

START = datetime(2024, 1, 1, tzinfo=UTC)
DATASET_ID = DatasetId.from_string("30000000-0000-4000-8000-000000000011")


class FakeReplayRepository:
    def __init__(self, *, omit_eth_open: bool = False) -> None:
        self._omit_eth_open = omit_eth_open
        self.dataset = SealedReplayDataset(
            dataset_id=DATASET_ID,
            requested_start=START,
            requested_end=START + timedelta(minutes=45),
            interval=CandleInterval.FIFTEEN_MINUTES,
            checksum=sha256(b"dataset").digest(),
            instruments=(BTC_USDT, ETH_USDT),
        )

    def require_sealed(self, dataset_id: DatasetId) -> SealedReplayDataset:
        assert dataset_id == DATASET_ID
        return self.dataset

    def completed_close_batch(
        self, dataset_id: DatasetId, boundary_timestamp: datetime
    ) -> tuple[CompletedCloseProjection, ...]:
        assert dataset_id == DATASET_ID
        opening = boundary_timestamp - timedelta(minutes=15)
        return tuple(_close(instrument, opening) for instrument in (BTC_USDT, ETH_USDT))

    def executable_open_batch(
        self, dataset_id: DatasetId, opening_timestamp: datetime
    ) -> tuple[ExecutableOpenProjection, ...]:
        assert dataset_id == DATASET_ID
        instruments = (BTC_USDT,) if self._omit_eth_open else (BTC_USDT, ETH_USDT)
        return tuple(_opening(instrument, opening_timestamp) for instrument in instruments)


def test_open_projection_contains_no_future_candle_fields() -> None:
    projection = _opening(BTC_USDT, START)
    names = {item.name for item in fields(projection)}

    assert {"high", "low", "close", "volume"}.isdisjoint(names)
    event = projection.to_event(observation_timestamp=START)
    assert event.executable_reference_open_price == Decimal("100")
    assert {item.name for item in fields(event)} == {
        "instrument",
        "interval",
        "opening_timestamp",
        "executable_reference_open_price",
        "source_identity",
        "observation_timestamp",
    }


def test_cursor_orders_btc_before_eth_and_advances_one_boundary_at_a_time() -> None:
    clock = SimulatedClock(START)
    cursor = SealedReplayCursor(
        repository=FakeReplayRepository(),
        dataset_id=DATASET_ID,
        clock=clock,
    )

    iterator = cursor.boundaries()
    first = next(iterator)

    assert tuple(item.event.instrument for item in first.completed_closes) == (
        BTC_USDT,
        ETH_USDT,
    )
    assert tuple(item.instrument for item in first.executable_opens) == (
        BTC_USDT,
        ETH_USDT,
    )
    assert clock.now() == START + timedelta(minutes=15)
    second = next(iterator)
    assert second.timestamp == START + timedelta(minutes=30)
    with pytest.raises(StopIteration):
        next(iterator)


def test_corrupt_sealed_boundary_gap_fails_closed() -> None:
    cursor = SealedReplayCursor(
        repository=FakeReplayRepository(omit_eth_open=True),
        dataset_id=DATASET_ID,
        clock=SimulatedClock(START),
    )

    with pytest.raises(ReplayContinuityError, match="every configured instrument"):
        next(cursor.boundaries())


def _close(
    instrument: InstrumentId,
    opening: datetime,
) -> CompletedCloseProjection:
    persistence_id = UUID(
        "00000000-0000-5000-8000-000000000001"
        if instrument == BTC_USDT
        else "00000000-0000-5000-8000-000000000002"
    )
    candle_id = CandleId.from_stable_key(persistence_id, opening.isoformat())
    return CompletedCloseProjection(
        candle_id=candle_id,
        instrument_persistence_id=persistence_id,
        event=CompletedCandleEvent(
            instrument=instrument,
            interval=CandleInterval.FIFTEEN_MINUTES,
            open_timestamp=opening,
            close_timestamp=opening + timedelta(minutes=15),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            volume=Decimal("10"),
            source_identity=f"{instrument}:{opening.isoformat()}",
            closed=True,
            validation_status=CandleValidationStatus.VALIDATED,
        ),
        canonical_checksum=sha256(
            f"{instrument}:{opening.isoformat()}".encode()
        ).digest(),
    )


def _opening(
    instrument: InstrumentId,
    opening: datetime,
) -> ExecutableOpenProjection:
    close = _close(instrument, opening)
    return ExecutableOpenProjection(
        historical_candle_id=close.candle_id,
        instrument_persistence_id=close.instrument_persistence_id,
        instrument=instrument,
        interval=CandleInterval.FIFTEEN_MINUTES,
        opening_timestamp=opening,
        executable_reference_open_price=Decimal("100"),
        source_identity=f"{instrument}:{opening.isoformat()}",
    )
