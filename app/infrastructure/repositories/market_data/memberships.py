"""Immutable ordered historical-dataset membership repository."""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import (
    CandleMatch,
    CandleMatchKind,
    DatasetMembershipRecord,
    InstrumentReference,
)
from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import CandleId, DatasetId
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    HistoricalDatasetCandleRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.market_data._shared import (
    MEMBERSHIP_NAMESPACE,
    stable_uuid,
)


class SqlAlchemyDatasetMembershipRepository:
    """Insert deterministic membership once and read its canonical order."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
        matches: tuple[CandleMatch, ...],
        *,
        dataset_start: datetime,
        added_at: datetime,
    ) -> int:
        """Insert missing non-conflicting members with timestamp-derived ordinals."""
        inserted = 0
        for match in matches:
            if match.kind is CandleMatchKind.CONFLICT:
                raise ValueError("conflicting candles cannot become dataset members")
            delta = match.candle.open_timestamp - dataset_start
            interval = timedelta(minutes=15)
            if delta < timedelta(0) or delta % interval != timedelta(0):
                raise ValueError("candle opening time cannot produce a dataset ordinal")
            ordinal = delta // interval
            membership_id = stable_uuid(
                MEMBERSHIP_NAMESPACE,
                f"{dataset_id}:{match.canonical_candle_id}",
            )
            statement = (
                insert(HistoricalDatasetCandleRow)
                .values(
                    id=membership_id,
                    historical_dataset_id=dataset_id.value,
                    candle_id=match.canonical_candle_id.value,
                    instrument_id=instrument_reference.persistence_id,
                    ordinal=ordinal,
                    added_at=added_at,
                )
                .on_conflict_do_nothing(
                    index_elements=(
                        HistoricalDatasetCandleRow.historical_dataset_id,
                        HistoricalDatasetCandleRow.candle_id,
                    )
                )
                .returning(HistoricalDatasetCandleRow.id)
            )
            if self._session.scalar(statement) is not None:
                inserted += 1
        return inserted

    def list_ordered(self, dataset_id: DatasetId) -> tuple[DatasetMembershipRecord, ...]:
        """Read instrument-major, time-ordered membership and candle checksums."""
        rows = self._session.execute(
            select(HistoricalDatasetCandleRow, CandleRow, InstrumentRow)
            .join(CandleRow, CandleRow.id == HistoricalDatasetCandleRow.candle_id)
            .join(InstrumentRow, InstrumentRow.id == HistoricalDatasetCandleRow.instrument_id)
            .where(HistoricalDatasetCandleRow.historical_dataset_id == dataset_id.value)
            .order_by(InstrumentRow.canonical_symbol, HistoricalDatasetCandleRow.ordinal)
        ).all()
        return tuple(
            DatasetMembershipRecord(
                instrument_reference=InstrumentReference(
                    persistence_id=instrument_row.id,
                    instrument=InstrumentId.parse(instrument_row.canonical_symbol),
                ),
                candle_id=CandleId(candle_row.id),
                open_timestamp=candle_row.open_time,
                ordinal=membership_row.ordinal,
                canonical_checksum=candle_row.canonical_checksum,
            )
            for membership_row, candle_row, instrument_row in rows
        )
