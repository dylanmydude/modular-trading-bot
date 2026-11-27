"""Phase-aware reads over sealed immutable historical datasets."""

from datetime import datetime

from sqlalchemy import select

from app.backtesting.replay_cursor import (
    CompletedCloseProjection,
    ExecutableOpenProjection,
    SealedReplayDataset,
)
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import CandleValidationStatus, InstrumentId
from app.domain.value_objects.identifiers import CandleId, DatasetId
from app.domain.value_objects.time import CandleInterval, ensure_utc
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    HistoricalDatasetCandleRow,
    HistoricalDatasetRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.database.session import SessionFactory


class ReplayDatasetError(RuntimeError):
    """Raised when immutable replay evidence is unavailable or inconsistent."""


class SqlAlchemySealedReplayRepository:
    """Read complete closes and open-only future projections separately."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def require_sealed(self, dataset_id: DatasetId) -> SealedReplayDataset:
        with self._session_factory() as session:
            row = session.get(HistoricalDatasetRow, dataset_id.value)
            if row is None or row.status != "SEALED" or row.dataset_checksum is None:
                raise ReplayDatasetError("backtest replay requires a sealed dataset")
            instruments = tuple(
                InstrumentId.parse(symbol)
                for symbol in session.scalars(
                    select(InstrumentRow.canonical_symbol)
                    .join(
                        HistoricalDatasetCandleRow,
                        HistoricalDatasetCandleRow.instrument_id == InstrumentRow.id,
                    )
                    .where(
                        HistoricalDatasetCandleRow.historical_dataset_id
                        == dataset_id.value
                    )
                    .distinct()
                    .order_by(InstrumentRow.canonical_symbol)
                )
            )
            if not instruments:
                raise ReplayDatasetError("sealed dataset has no replay instruments")
            return SealedReplayDataset(
                dataset_id=dataset_id,
                requested_start=row.requested_start,
                requested_end=row.requested_end,
                interval=CandleInterval(row.interval_code),
                checksum=row.dataset_checksum,
                instruments=instruments,
            )

    def completed_close_batch(
        self,
        dataset_id: DatasetId,
        boundary_timestamp: datetime,
    ) -> tuple[CompletedCloseProjection, ...]:
        """Materialise full rows only once their close boundary is reached."""
        boundary = ensure_utc(boundary_timestamp, "completed replay boundary")
        self.require_sealed(dataset_id)
        with self._session_factory() as session:
            rows = session.execute(
                select(
                    CandleRow.id,
                    CandleRow.instrument_id,
                    InstrumentRow.canonical_symbol,
                    CandleRow.interval_code,
                    CandleRow.open_time,
                    CandleRow.close_time,
                    CandleRow.open,
                    CandleRow.high,
                    CandleRow.low,
                    CandleRow.close,
                    CandleRow.volume,
                    CandleRow.source_identifier,
                    CandleRow.is_closed,
                    CandleRow.validation_status,
                    CandleRow.canonical_checksum,
                )
                .join(
                    HistoricalDatasetCandleRow,
                    HistoricalDatasetCandleRow.candle_id == CandleRow.id,
                )
                .join(InstrumentRow, InstrumentRow.id == CandleRow.instrument_id)
                .where(
                    HistoricalDatasetCandleRow.historical_dataset_id == dataset_id.value,
                    CandleRow.close_time == boundary,
                )
                .order_by(InstrumentRow.canonical_symbol)
            ).all()
        return tuple(
            CompletedCloseProjection(
                candle_id=CandleId(row.id),
                instrument_persistence_id=row.instrument_id,
                event=CompletedCandleEvent(
                    instrument=InstrumentId.parse(row.canonical_symbol),
                    interval=CandleInterval(row.interval_code),
                    open_timestamp=row.open_time,
                    close_timestamp=row.close_time,
                    open=row.open,
                    high=row.high,
                    low=row.low,
                    close=row.close,
                    volume=row.volume,
                    source_identity=row.source_identifier,
                    closed=row.is_closed,
                    validation_status=(
                        CandleValidationStatus.VALIDATED
                        if row.validation_status == "VALID"
                        else CandleValidationStatus.INVALID
                    ),
                ),
                canonical_checksum=row.canonical_checksum,
            )
            for row in rows
        )

    def executable_open_batch(
        self,
        dataset_id: DatasetId,
        opening_timestamp: datetime,
    ) -> tuple[ExecutableOpenProjection, ...]:
        """Select no high, low, close or volume column at the open boundary."""
        opening = ensure_utc(opening_timestamp, "executable replay opening")
        self.require_sealed(dataset_id)
        with self._session_factory() as session:
            rows = session.execute(
                select(
                    CandleRow.id,
                    CandleRow.instrument_id,
                    InstrumentRow.canonical_symbol,
                    CandleRow.interval_code,
                    CandleRow.open_time,
                    CandleRow.open,
                    CandleRow.source_identifier,
                )
                .join(
                    HistoricalDatasetCandleRow,
                    HistoricalDatasetCandleRow.candle_id == CandleRow.id,
                )
                .join(InstrumentRow, InstrumentRow.id == CandleRow.instrument_id)
                .where(
                    HistoricalDatasetCandleRow.historical_dataset_id == dataset_id.value,
                    CandleRow.open_time == opening,
                )
                .order_by(InstrumentRow.canonical_symbol)
            ).all()
        return tuple(
            ExecutableOpenProjection(
                historical_candle_id=CandleId(row.id),
                instrument_persistence_id=row.instrument_id,
                instrument=InstrumentId.parse(row.canonical_symbol),
                interval=CandleInterval(row.interval_code),
                opening_timestamp=row.open_time,
                executable_reference_open_price=row.open,
                source_identity=row.source_identifier,
            )
            for row in rows
        )


__all__ = ["ReplayDatasetError", "SqlAlchemySealedReplayRepository"]
