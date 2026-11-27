"""Restartable historical-import checkpoint repository."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import (
    ImportCheckpointRecord,
    ImportCheckpointState,
    InstrumentReference,
)
from app.domain.models.market_data import InstrumentId
from app.domain.value_objects.identifiers import DatasetId
from app.infrastructure.database.mappings.market_data import MarketDataImportCheckpointRow
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.market_data._shared import (
    CHECKPOINT_NAMESPACE,
    stable_uuid,
)
from app.infrastructure.repositories.market_data.errors import CheckpointConflictError


class SqlAlchemyImportCheckpointRepository:
    """Advance a locked cursor only after its page facts are durable."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
        *,
        requested_start: datetime,
        updated_at: datetime,
    ) -> ImportCheckpointRecord:
        """Insert one stable starting cursor or verify the existing one."""
        checkpoint_id = stable_uuid(
            CHECKPOINT_NAMESPACE,
            f"{dataset_id}:{instrument_reference.instrument}",
        )
        statement = (
            insert(MarketDataImportCheckpointRow)
            .values(
                id=checkpoint_id,
                historical_dataset_id=dataset_id.value,
                instrument_id=instrument_reference.persistence_id,
                next_open_time=requested_start,
                last_persisted_open_time=None,
                page_count=0,
                row_count=0,
                state=ImportCheckpointState.PENDING.value,
                last_error_code=None,
                lock_version=0,
                updated_at=updated_at,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    MarketDataImportCheckpointRow.historical_dataset_id,
                    MarketDataImportCheckpointRow.instrument_id,
                )
            )
        )
        self._session.execute(statement)
        checkpoint = self.get(dataset_id, instrument_reference)
        if checkpoint.checkpoint_id != checkpoint_id:
            raise CheckpointConflictError("checkpoint natural key has a conflicting identity")
        return checkpoint

    def get(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
    ) -> ImportCheckpointRecord:
        """Read the current cursor."""
        row = self._session.scalar(
            select(MarketDataImportCheckpointRow).where(
                MarketDataImportCheckpointRow.historical_dataset_id == dataset_id.value,
                MarketDataImportCheckpointRow.instrument_id
                == instrument_reference.persistence_id,
            )
        )
        if row is None:
            raise CheckpointConflictError("import checkpoint does not exist")
        return self._to_record(row, instrument_reference)

    def get_for_update(
        self,
        dataset_id: DatasetId,
        instrument_reference: InstrumentReference,
    ) -> ImportCheckpointRecord:
        """Lock the exact per-instrument cursor."""
        row = self._session.scalar(
            select(MarketDataImportCheckpointRow)
            .where(
                MarketDataImportCheckpointRow.historical_dataset_id == dataset_id.value,
                MarketDataImportCheckpointRow.instrument_id
                == instrument_reference.persistence_id,
            )
            .with_for_update()
        )
        if row is None:
            raise CheckpointConflictError("import checkpoint does not exist")
        return self._to_record(row, instrument_reference)

    def advance(
        self,
        checkpoint: ImportCheckpointRecord,
        *,
        expected_next_open_time: datetime,
        next_open_time: datetime,
        last_persisted_open_time: datetime,
        persisted_rows: int,
        complete: bool,
        updated_at: datetime,
    ) -> ImportCheckpointRecord:
        """Advance the exact cursor and progress counters once."""
        row = self._locked_row(checkpoint)
        self._verify_expected(row, checkpoint, expected_next_open_time)
        if next_open_time <= expected_next_open_time or persisted_rows <= 0:
            raise ValueError("checkpoint progress must move forwards with persisted rows")
        row.next_open_time = next_open_time
        row.last_persisted_open_time = last_persisted_open_time
        row.page_count += 1
        row.row_count += persisted_rows
        row.state = (
            ImportCheckpointState.COMPLETE.value
            if complete
            else ImportCheckpointState.IMPORTING.value
        )
        row.last_error_code = None
        row.lock_version += 1
        row.updated_at = updated_at
        self._session.flush()
        return self._to_record(row, checkpoint.instrument_reference)

    def pause(
        self,
        checkpoint: ImportCheckpointRecord,
        *,
        expected_next_open_time: datetime,
        error_code: str,
        updated_at: datetime,
    ) -> ImportCheckpointRecord:
        """Persist a validation block without moving the import cursor."""
        row = self._locked_row(checkpoint)
        self._verify_expected(row, checkpoint, expected_next_open_time)
        if not error_code:
            raise ValueError("paused checkpoint requires an error code")
        row.state = ImportCheckpointState.PAUSED.value
        row.last_error_code = error_code
        row.lock_version += 1
        row.updated_at = updated_at
        self._session.flush()
        return self._to_record(row, checkpoint.instrument_reference)

    def list_for_dataset(self, dataset_id: DatasetId) -> tuple[ImportCheckpointRecord, ...]:
        """Read all cursors in canonical instrument order."""
        rows = self._session.execute(
            select(MarketDataImportCheckpointRow, InstrumentRow)
            .join(InstrumentRow, InstrumentRow.id == MarketDataImportCheckpointRow.instrument_id)
            .where(MarketDataImportCheckpointRow.historical_dataset_id == dataset_id.value)
            .order_by(InstrumentRow.canonical_symbol)
        ).all()
        return tuple(
            self._to_record(
                checkpoint_row,
                InstrumentReference(
                    persistence_id=instrument_row.id,
                    instrument=InstrumentId.parse(instrument_row.canonical_symbol),
                ),
            )
            for checkpoint_row, instrument_row in rows
        )

    def _locked_row(
        self,
        checkpoint: ImportCheckpointRecord,
    ) -> MarketDataImportCheckpointRow:
        row = self._session.scalar(
            select(MarketDataImportCheckpointRow)
            .where(MarketDataImportCheckpointRow.id == checkpoint.checkpoint_id)
            .with_for_update()
        )
        if row is None:
            raise CheckpointConflictError("import checkpoint no longer exists")
        return row

    @staticmethod
    def _verify_expected(
        row: MarketDataImportCheckpointRow,
        checkpoint: ImportCheckpointRecord,
        expected_next_open_time: datetime,
    ) -> None:
        if (
            row.next_open_time != expected_next_open_time
            or row.lock_version != checkpoint.lock_version
        ):
            raise CheckpointConflictError("import checkpoint advanced while its page was fetched")
        if row.state == ImportCheckpointState.COMPLETE.value:
            raise CheckpointConflictError("a completed import checkpoint cannot advance")

    @staticmethod
    def _to_record(
        row: MarketDataImportCheckpointRow,
        instrument_reference: InstrumentReference,
    ) -> ImportCheckpointRecord:
        return ImportCheckpointRecord(
            checkpoint_id=row.id,
            dataset_id=DatasetId(row.historical_dataset_id),
            instrument_reference=instrument_reference,
            next_open_time=row.next_open_time,
            last_persisted_open_time=row.last_persisted_open_time,
            page_count=row.page_count,
            row_count=row.row_count,
            state=ImportCheckpointState(row.state),
            last_error_code=row.last_error_code,
            lock_version=row.lock_version,
        )
