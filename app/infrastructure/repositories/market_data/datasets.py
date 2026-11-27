"""Historical-dataset lifecycle repository."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import (
    HistoricalDatasetRecord,
    HistoricalDatasetStatus,
)
from app.domain.value_objects.identifiers import DatasetId
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.database.mappings.market_data import HistoricalDatasetRow
from app.infrastructure.repositories.market_data._shared import DATASET_NAMESPACE, stable_uuid
from app.infrastructure.repositories.market_data.errors import (
    DatasetStateError,
    ImmutableRecordConflictError,
)


class SqlAlchemyHistoricalDatasetRepository:
    """Create/resume by key and make sealing a checked terminal transition."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(
        self,
        *,
        dataset_key: str,
        requested_start: datetime,
        requested_end: datetime,
        interval: CandleInterval,
        created_at: datetime,
    ) -> HistoricalDatasetRecord:
        """Insert the stable dataset identity or verify an existing scope."""
        if not dataset_key.strip():
            raise ValueError("dataset key must not be empty")
        dataset_uuid = stable_uuid(DATASET_NAMESPACE, dataset_key)
        statement = (
            insert(HistoricalDatasetRow)
            .values(
                id=dataset_uuid,
                dataset_key=dataset_key,
                source="BINANCE",
                interval_code=interval.value,
                requested_start=requested_start,
                requested_end=requested_end,
                status=HistoricalDatasetStatus.BUILDING.value,
                dataset_checksum=None,
                candle_count=0,
                created_at=created_at,
                sealed_at=None,
                failure_summary=None,
            )
            .on_conflict_do_nothing(index_elements=(HistoricalDatasetRow.dataset_key,))
        )
        self._session.execute(statement)
        row = self._session.scalar(
            select(HistoricalDatasetRow).where(HistoricalDatasetRow.dataset_key == dataset_key)
        )
        if row is None:
            raise RuntimeError("dataset insert did not produce a readable row")
        if (
            row.id != dataset_uuid
            or row.source != "BINANCE"
            or row.interval_code != interval.value
            or row.requested_start != requested_start
            or row.requested_end != requested_end
        ):
            raise ImmutableRecordConflictError(
                "dataset key exists with different immutable import scope"
            )
        return self._to_record(row)

    def get(self, dataset_id: DatasetId) -> HistoricalDatasetRecord:
        """Read one dataset state."""
        row = self._session.get(HistoricalDatasetRow, dataset_id.value)
        if row is None:
            raise DatasetStateError("historical dataset does not exist")
        return self._to_record(row)

    def get_for_update(self, dataset_id: DatasetId) -> HistoricalDatasetRecord:
        """Lock one dataset transition."""
        row = self._session.scalar(
            select(HistoricalDatasetRow)
            .where(HistoricalDatasetRow.id == dataset_id.value)
            .with_for_update()
        )
        if row is None:
            raise DatasetStateError("historical dataset does not exist")
        return self._to_record(row)

    def seal(
        self,
        dataset_id: DatasetId,
        *,
        checksum: bytes,
        candle_count: int,
        sealed_at: datetime,
    ) -> HistoricalDatasetRecord:
        """Set checksum, count and terminal state together under the dataset lock."""
        row = self._session.scalar(
            select(HistoricalDatasetRow)
            .where(HistoricalDatasetRow.id == dataset_id.value)
            .with_for_update()
        )
        if row is None:
            raise DatasetStateError("historical dataset does not exist")
        if row.status == HistoricalDatasetStatus.SEALED.value:
            if row.dataset_checksum != checksum or row.candle_count != candle_count:
                raise ImmutableRecordConflictError(
                    "sealed dataset does not match the recomputed identity"
                )
            return self._to_record(row)
        if row.status not in {
            HistoricalDatasetStatus.BUILDING.value,
            HistoricalDatasetStatus.VALIDATING.value,
        }:
            raise DatasetStateError(f"dataset cannot seal from status {row.status}")
        if len(checksum) != 32 or candle_count <= 0:
            raise ValueError("sealed dataset requires a checksum and positive candle count")
        row.status = HistoricalDatasetStatus.SEALED.value
        row.dataset_checksum = checksum
        row.candle_count = candle_count
        row.sealed_at = sealed_at
        row.failure_summary = None
        self._session.flush()
        return self._to_record(row)

    @staticmethod
    def _to_record(row: HistoricalDatasetRow) -> HistoricalDatasetRecord:
        return HistoricalDatasetRecord(
            dataset_id=DatasetId(row.id),
            dataset_key=row.dataset_key,
            source=row.source,
            interval=CandleInterval(row.interval_code),
            requested_start=row.requested_start,
            requested_end=row.requested_end,
            status=HistoricalDatasetStatus(row.status),
            dataset_checksum=row.dataset_checksum,
            candle_count=row.candle_count,
            sealed_at=row.sealed_at,
        )
