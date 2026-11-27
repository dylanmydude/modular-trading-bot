"""PostgreSQL evidence tests for duplicates, conflicts and continuity failures."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.application.services.import_market_data import (
    HistoricalImportRequest,
    HistoricalMarketDataImportService,
    PageImportStatus,
)
from app.application.services.seal_dataset import (
    DatasetNotSealableError,
    HistoricalDatasetSealingService,
)
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.market_data import (
    BTC_USDT,
    ETH_USDT,
    CandlePage,
    CompletedCandle,
    InstrumentId,
    InstrumentRules,
)
from app.domain.value_objects.identifiers import JobId
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.database.mappings.market_data import (
    CandleRow,
    CandleSourceObservationRow,
    HistoricalDatasetCandleRow,
    MarketDataImportCheckpointRow,
)
from app.infrastructure.market_data.binance.dto import (
    parse_exchange_info_payload,
    parse_kline_payload,
)
from app.infrastructure.market_data.binance.mapper import (
    map_completed_candle,
    map_instrument_rules,
)

from .conftest import DatabaseHarness, FixedClock, load_fixture

START = datetime(2024, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class StaticMarketDataProvider:
    """Exchange-neutral fake used to inject source ordering conditions."""

    candles: dict[InstrumentId, tuple[CompletedCandle, ...]]
    rules: dict[InstrumentId, InstrumentRules]

    def get_completed_candles(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> CandlePage:
        assert interval is CandleInterval.FIFTEEN_MINUTES
        assert cursor is None
        selected = tuple(
            candle for candle in self.candles[instrument] if start <= candle.open_timestamp < end
        )
        return CandlePage(candles=selected, next_cursor=None)

    def get_completed_candle_event(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_open_timestamp: datetime,
    ) -> CompletedCandleEvent | None:
        return None

    def observe_executable_open(
        self,
        instrument: InstrumentId,
        interval: CandleInterval,
        expected_opening_timestamp: datetime,
    ) -> ExecutableOpenEvent | None:
        return None

    def get_instrument_rules(self, instrument: InstrumentId) -> InstrumentRules:
        return self.rules[instrument]


def _recorded_candles(
    instrument: InstrumentId,
    fixture_name: str,
    *,
    count: int,
) -> tuple[CompletedCandle, ...]:
    payload = parse_kline_payload(load_fixture(fixture_name))
    observed_at = START + timedelta(hours=7)
    return tuple(
        map_completed_candle(
            kline=row,
            instrument=instrument,
            interval=CandleInterval.FIFTEEN_MINUTES,
            observation_timestamp=observed_at,
        )
        for row in payload[:count]
    )


def _rules(instrument: InstrumentId, fixture_name: str) -> InstrumentRules:
    return map_instrument_rules(
        exchange_info=parse_exchange_info_payload(load_fixture(fixture_name)),
        instrument=instrument,
        observation_timestamp=START + timedelta(hours=7),
    )


def _provider(
    *,
    btc: tuple[CompletedCandle, ...],
    eth: tuple[CompletedCandle, ...],
) -> StaticMarketDataProvider:
    return StaticMarketDataProvider(
        candles={BTC_USDT: btc, ETH_USDT: eth},
        rules={
            BTC_USDT: _rules(BTC_USDT, "btcusdt_exchange_info.json"),
            ETH_USDT: _rules(ETH_USDT, "ethusdt_exchange_info.json"),
        },
    )


def _service(
    database: DatabaseHarness,
    clock: FixedClock,
    provider: StaticMarketDataProvider,
) -> HistoricalMarketDataImportService:
    return HistoricalMarketDataImportService(
        market_data_provider=provider,
        unit_of_work_factory=database.unit_of_work_factory,
        clock=clock,
    )


def test_identical_duplicate_reuses_canonical_candle_and_membership_is_idempotent(
    database_harness: DatabaseHarness,
    fixed_clock: FixedClock,
    unique_key: str,
) -> None:
    btc = _recorded_candles(BTC_USDT, "btcusdt_warmup_15m.json", count=1)
    eth = _recorded_candles(ETH_USDT, "ethusdt_warmup_15m.json", count=1)
    provider = _provider(btc=btc, eth=eth)

    first_job = JobId.new()
    database_harness.add_import_job(first_job, key=f"first-{unique_key}")
    first_request = HistoricalImportRequest(
        dataset_key=f"first-dataset-{unique_key}",
        requested_start=START,
        requested_end=START + timedelta(minutes=15),
        job_id=first_job,
    )
    first_service = _service(database_harness, fixed_clock, provider)
    first_dataset = first_service.run(first_request)
    HistoricalDatasetSealingService(
        unit_of_work_factory=database_harness.unit_of_work_factory,
        clock=fixed_clock,
    ).seal(first_dataset.dataset_id)

    duplicate_job = JobId.new()
    database_harness.add_import_job(duplicate_job, key=f"duplicate-{unique_key}")
    duplicate_request = HistoricalImportRequest(
        dataset_key=f"duplicate-dataset-{unique_key}",
        requested_start=START,
        requested_end=START + timedelta(minutes=15),
        job_id=duplicate_job,
    )
    duplicate_dataset = _service(database_harness, fixed_clock, provider).run(
        duplicate_request
    )

    connection = database_harness.connection
    assert connection.scalar(select(func.count()).select_from(CandleRow)) == 2
    assert (
        connection.scalar(select(func.count()).select_from(HistoricalDatasetCandleRow))
        == 4
    )
    assert connection.scalar(
        select(func.count())
        .select_from(CandleSourceObservationRow)
        .where(
            CandleSourceObservationRow.job_id == duplicate_job.value,
            CandleSourceObservationRow.outcome == "IDENTICAL_DUPLICATE",
        )
    ) == 2
    assert connection.scalar(
        select(func.count())
        .select_from(HistoricalDatasetCandleRow)
        .where(
            HistoricalDatasetCandleRow.historical_dataset_id
            == duplicate_dataset.dataset_id.value
        )
    ) == 2


def test_conflicting_candle_is_quarantined_without_overwriting_canonical_fact(
    database_harness: DatabaseHarness,
    fixed_clock: FixedClock,
    unique_key: str,
) -> None:
    btc = _recorded_candles(BTC_USDT, "btcusdt_warmup_15m.json", count=1)
    eth = _recorded_candles(ETH_USDT, "ethusdt_warmup_15m.json", count=1)
    base_provider = _provider(btc=btc, eth=eth)
    base_job = JobId.new()
    database_harness.add_import_job(base_job, key=f"canonical-{unique_key}")
    base = _service(database_harness, fixed_clock, base_provider).run(
        HistoricalImportRequest(
            dataset_key=f"canonical-dataset-{unique_key}",
            requested_start=START,
            requested_end=START + timedelta(minutes=15),
            job_id=base_job,
        )
    )
    HistoricalDatasetSealingService(
        unit_of_work_factory=database_harness.unit_of_work_factory,
        clock=fixed_clock,
    ).seal(base.dataset_id)

    conflicting_btc = (replace(btc[0], close=Decimal("42002")),)
    conflict_job = JobId.new()
    database_harness.add_import_job(conflict_job, key=f"conflict-{unique_key}")
    conflict_service = _service(
        database_harness,
        fixed_clock,
        _provider(btc=conflicting_btc, eth=eth),
    )
    conflict_request = HistoricalImportRequest(
        dataset_key=f"conflict-dataset-{unique_key}",
        requested_start=START,
        requested_end=START + timedelta(minutes=15),
        job_id=conflict_job,
    )
    conflict_dataset = conflict_service.prepare_dataset(conflict_request)

    result = conflict_service.import_next_page(
        conflict_dataset.dataset_id,
        instrument=BTC_USDT,
        job_id=conflict_job,
    )

    assert result.status is PageImportStatus.BLOCKED
    assert result.validation_codes == ("CONFLICTING_CANDLE",)
    connection = database_harness.connection
    canonical_close = connection.scalar(
        select(CandleRow.close).where(
            CandleRow.open_time == START,
            CandleRow.source_symbol == "BTCUSDT",
        )
    )
    assert canonical_close == Decimal("42001")
    assert connection.scalar(
        select(func.count())
        .select_from(CandleSourceObservationRow)
        .where(
            CandleSourceObservationRow.job_id == conflict_job.value,
            CandleSourceObservationRow.outcome == "CONFLICT",
        )
    ) == 1
    assert connection.scalar(
        select(func.count())
        .select_from(HistoricalDatasetCandleRow)
        .where(
            HistoricalDatasetCandleRow.historical_dataset_id
            == conflict_dataset.dataset_id.value
        )
    ) == 0
    with pytest.raises(DatasetNotSealableError):
        HistoricalDatasetSealingService(
            unit_of_work_factory=database_harness.unit_of_work_factory,
            clock=fixed_clock,
        ).seal(conflict_dataset.dataset_id)


@pytest.mark.parametrize(
    ("order", "expected_code"),
    [
        ((0, 2), "CANDLE_GAP"),
        ((1, 0), "CANDLE_OUT_OF_ORDER"),
    ],
)
def test_gap_or_out_of_order_page_pauses_without_canonical_membership(
    database_harness: DatabaseHarness,
    fixed_clock: FixedClock,
    unique_key: str,
    order: tuple[int, ...],
    expected_code: str,
) -> None:
    btc_source = _recorded_candles(BTC_USDT, "btcusdt_warmup_15m.json", count=3)
    eth = _recorded_candles(ETH_USDT, "ethusdt_warmup_15m.json", count=3)
    provider = _provider(btc=tuple(btc_source[index] for index in order), eth=eth)
    job_id = JobId.new()
    database_harness.add_import_job(job_id, key=f"quality-{expected_code}-{unique_key}")
    request = HistoricalImportRequest(
        dataset_key=f"quality-dataset-{expected_code}-{unique_key}",
        requested_start=START,
        requested_end=START + timedelta(minutes=45 if expected_code == "CANDLE_GAP" else 30),
        job_id=job_id,
    )
    service = _service(database_harness, fixed_clock, provider)
    dataset = service.prepare_dataset(request)

    result = service.import_next_page(dataset.dataset_id, instrument=BTC_USDT, job_id=job_id)

    assert result.status is PageImportStatus.BLOCKED
    assert expected_code in result.validation_codes
    connection = database_harness.connection
    checkpoint = connection.execute(
        select(
            MarketDataImportCheckpointRow.state,
            MarketDataImportCheckpointRow.next_open_time,
            MarketDataImportCheckpointRow.last_error_code,
        ).where(
            MarketDataImportCheckpointRow.historical_dataset_id == dataset.dataset_id.value,
            MarketDataImportCheckpointRow.last_error_code.is_not(None),
        )
    ).first()
    assert checkpoint == ("PAUSED", START, expected_code)
    assert connection.scalar(select(func.count()).select_from(CandleRow)) == 0
    assert connection.scalar(select(func.count()).select_from(HistoricalDatasetCandleRow)) == 0
    observation_count = connection.scalar(
        select(func.count())
        .select_from(CandleSourceObservationRow)
        .where(CandleSourceObservationRow.job_id == job_id.value)
    )
    assert observation_count is not None and observation_count >= 1
    with pytest.raises(DatasetNotSealableError):
        HistoricalDatasetSealingService(
            unit_of_work_factory=database_harness.unit_of_work_factory,
            clock=fixed_clock,
        ).seal(dataset.dataset_id)
