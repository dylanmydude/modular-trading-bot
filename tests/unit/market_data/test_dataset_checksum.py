"""Deterministic dataset identity tests."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.application.ports.market_data_persistence import (
    DatasetMembershipRecord,
    HistoricalDatasetRecord,
    HistoricalDatasetStatus,
    InstrumentReference,
)
from app.application.services.seal_dataset import calculate_dataset_checksum
from app.domain.models.market_data import BTC_USDT, ETH_USDT
from app.domain.value_objects.identifiers import CandleId, DatasetId
from app.domain.value_objects.time import CandleInterval

START = datetime(2024, 1, 1, tzinfo=UTC)


def _dataset() -> HistoricalDatasetRecord:
    return HistoricalDatasetRecord(
        dataset_id=DatasetId(UUID("10000000-0000-5000-8000-000000000001")),
        dataset_key="checksum-test",
        source="BINANCE",
        interval=CandleInterval.FIFTEEN_MINUTES,
        requested_start=START,
        requested_end=START + timedelta(minutes=15),
        status=HistoricalDatasetStatus.BUILDING,
        dataset_checksum=None,
        candle_count=0,
        sealed_at=None,
    )


def _memberships() -> tuple[DatasetMembershipRecord, ...]:
    return (
        DatasetMembershipRecord(
            instrument_reference=InstrumentReference(
                UUID("00000000-0000-5000-8000-000000000001"),
                BTC_USDT,
            ),
            candle_id=CandleId(UUID("20000000-0000-5000-8000-000000000001")),
            open_timestamp=START,
            ordinal=0,
            canonical_checksum=bytes.fromhex("11" * 32),
        ),
        DatasetMembershipRecord(
            instrument_reference=InstrumentReference(
                UUID("00000000-0000-5000-8000-000000000002"),
                ETH_USDT,
            ),
            candle_id=CandleId(UUID("20000000-0000-5000-8000-000000000002")),
            open_timestamp=START,
            ordinal=0,
            canonical_checksum=bytes.fromhex("22" * 32),
        ),
    )


def test_dataset_checksum_is_repeatable_and_order_sensitive() -> None:
    dataset = _dataset()
    members = _memberships()

    first = calculate_dataset_checksum(dataset, members)
    second = calculate_dataset_checksum(dataset, members)
    reversed_members = calculate_dataset_checksum(dataset, tuple(reversed(members)))

    assert len(first) == 32
    assert first == second
    assert first != reversed_members
