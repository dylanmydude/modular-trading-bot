"""Happy-path, restart and transaction tests for historical imports."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.application.services.import_market_data import (
    HistoricalImportRequest,
    HistoricalMarketDataImportService,
    PageImportStatus,
)
from app.application.services.seal_dataset import HistoricalDatasetSealingService
from app.domain.models.market_data import BTC_USDT
from app.domain.value_objects.identifiers import JobId
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    CandleSourceObservationRow,
    HistoricalDatasetCandleRow,
    MarketDataImportCheckpointRow,
)
from app.infrastructure.database.mappings.reference_configuration import (
    InstrumentRuleVersionRow,
)

from .conftest import DatabaseHarness, FixedClock, recorded_provider

START = datetime(2024, 1, 1, tzinfo=UTC)
END = START + timedelta(hours=6)
BTC_USDT_ID = UUID("00000000-0000-5000-8000-000000000001")


def _service(
    database: DatabaseHarness,
    clock: FixedClock,
    *,
    page_limit: int,
) -> HistoricalMarketDataImportService:
    return HistoricalMarketDataImportService(
        market_data_provider=recorded_provider(clock, page_limit=page_limit),
        unit_of_work_factory=database.unit_of_work_factory,
        clock=clock,
    )


def test_two_instrument_warmup_dataset_imports_and_seals_reproducibly(
    database_harness: DatabaseHarness,
    fixed_clock: FixedClock,
    unique_key: str,
) -> None:
    job_id = JobId.new()
    database_harness.add_import_job(job_id, key=f"happy-{unique_key}")
    request = HistoricalImportRequest(
        dataset_key=f"warmup-{unique_key}",
        requested_start=START,
        requested_end=END,
        job_id=job_id,
    )
    service = _service(database_harness, fixed_clock, page_limit=5)
    sealing = HistoricalDatasetSealingService(
        unit_of_work_factory=database_harness.unit_of_work_factory,
        clock=fixed_clock,
    )

    imported = service.run(request)
    sealed = sealing.seal(imported.dataset_id)
    repeated_import = service.run(request)
    repeated_seal = sealing.seal(imported.dataset_id)

    assert sealed.dataset_checksum is not None
    assert len(sealed.dataset_checksum) == 32
    assert repeated_import.dataset_id == sealed.dataset_id
    assert repeated_seal.dataset_checksum == sealed.dataset_checksum
    assert repeated_seal.candle_count == 48

    connection = database_harness.connection
    assert connection.scalar(select(func.count()).select_from(CandleRow)) == 48
    assert (
        connection.scalar(select(func.count()).select_from(HistoricalDatasetCandleRow))
        == 48
    )
    assert (
        connection.scalar(select(func.count()).select_from(CandleSourceObservationRow))
        == 48
    )
    assert (
        connection.scalar(select(func.count()).select_from(InstrumentRuleVersionRow))
        == 2
    )
    checkpoint_rows = connection.execute(
        select(
            MarketDataImportCheckpointRow.state,
            MarketDataImportCheckpointRow.page_count,
            MarketDataImportCheckpointRow.row_count,
            MarketDataImportCheckpointRow.next_open_time,
        ).order_by(MarketDataImportCheckpointRow.instrument_id)
    ).all()
    assert [tuple(row) for row in checkpoint_rows] == [
        ("COMPLETE", 5, 24, END),
        ("COMPLETE", 5, 24, END),
    ]
    ordinals = connection.scalars(
        select(HistoricalDatasetCandleRow.ordinal)
        .where(HistoricalDatasetCandleRow.historical_dataset_id == sealed.dataset_id.value)
        .order_by(
            HistoricalDatasetCandleRow.instrument_id,
            HistoricalDatasetCandleRow.ordinal,
        )
    ).all()
    assert ordinals == list(range(24)) + list(range(24))

def test_page_transaction_rolls_back_and_retries_from_exact_checkpoint(
    database_harness: DatabaseHarness,
    fixed_clock: FixedClock,
    unique_key: str,
) -> None:
    job_id = JobId.new()
    database_harness.add_import_job(job_id, key=f"rollback-{unique_key}")
    request = HistoricalImportRequest(
        dataset_key=f"rollback-dataset-{unique_key}",
        requested_start=START,
        requested_end=START + timedelta(minutes=30),
        job_id=job_id,
    )
    service = _service(database_harness, fixed_clock, page_limit=2)
    dataset = service.prepare_dataset(request)

    def fail_first_page_flush(
        _session: Session,
        _flush_context: object,
        _instances: object,
    ) -> None:
        raise RuntimeError("injected page failure")

    event.listen(Session, "before_flush", fail_first_page_flush, once=True)
    with pytest.raises(RuntimeError, match="injected page failure"):
        service.import_next_page(dataset.dataset_id, instrument=BTC_USDT, job_id=job_id)

    connection = database_harness.connection
    assert connection.scalar(select(func.count()).select_from(CandleRow)) == 0
    assert connection.scalar(select(func.count()).select_from(CandleSourceObservationRow)) == 0
    assert connection.scalar(select(func.count()).select_from(HistoricalDatasetCandleRow)) == 0
    checkpoint = connection.execute(
        select(
            MarketDataImportCheckpointRow.next_open_time,
            MarketDataImportCheckpointRow.page_count,
            MarketDataImportCheckpointRow.row_count,
        ).where(
            MarketDataImportCheckpointRow.historical_dataset_id == dataset.dataset_id.value,
            MarketDataImportCheckpointRow.instrument_id
            == BTC_USDT_ID,
        )
    ).one()
    assert checkpoint == (START, 0, 0)

    retried = service.import_next_page(
        dataset.dataset_id,
        instrument=BTC_USDT,
        job_id=job_id,
    )
    assert retried.status is PageImportStatus.COMPLETE
    assert retried.inserted_candles == 2
    assert retried.checkpoint.next_open_time == START + timedelta(minutes=30)


def test_sealed_membership_rejects_further_insert(
    database_harness: DatabaseHarness,
    fixed_clock: FixedClock,
    unique_key: str,
) -> None:
    job_id = JobId.new()
    database_harness.add_import_job(job_id, key=f"immutable-{unique_key}")
    request = HistoricalImportRequest(
        dataset_key=f"immutable-dataset-{unique_key}",
        requested_start=START,
        requested_end=START + timedelta(minutes=15),
        job_id=job_id,
    )
    service = _service(database_harness, fixed_clock, page_limit=1)
    imported = service.run(request)
    sealed = HistoricalDatasetSealingService(
        unit_of_work_factory=database_harness.unit_of_work_factory,
        clock=fixed_clock,
    ).seal(imported.dataset_id)

    with (
        pytest.raises(DBAPIError, match="BUILDING dataset"),
        database_harness.unit_of_work_factory() as unit,
    ):
        reference = unit.instruments.require(BTC_USDT)
        candle = unit.candles.classify(
            reference,
            recorded_provider(fixed_clock, page_limit=1)
            .get_completed_candles(
                BTC_USDT,
                sealed.interval,
                START,
                START + timedelta(minutes=15),
            )
            .candles,
        )
        unit.memberships.add(
            sealed.dataset_id,
            reference,
            candle,
            dataset_start=START,
            added_at=fixed_clock.now(),
        )
