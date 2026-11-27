"""Continuity validation and deterministic historical-dataset sealing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from app.application.ports.clock import Clock
from app.application.ports.market_data_persistence import (
    DatasetMembershipRecord,
    HistoricalDatasetRecord,
    HistoricalDatasetStatus,
    ImportCheckpointRecord,
    ImportCheckpointState,
    MarketDataImportUnitOfWorkFactory,
)
from app.application.services.import_market_data import VERSION_ONE_IMPORT_INSTRUMENTS
from app.domain.value_objects.identifiers import DatasetId
from app.domain.value_objects.time import ensure_utc


class DatasetNotSealableError(RuntimeError):
    """Dataset evidence is incomplete, discontinuous or inconsistent."""


def calculate_dataset_checksum(
    dataset: HistoricalDatasetRecord,
    memberships: tuple[DatasetMembershipRecord, ...],
) -> bytes:
    """Hash immutable scope and instrument-major ordered candle checksums."""
    digest = sha256()
    header = {
        "checksum_schema": "historical-dataset-v1",
        "source": dataset.source,
        "interval": dataset.interval.value,
        "requested_start": _utc_text(dataset.requested_start),
        "requested_end": _utc_text(dataset.requested_end),
    }
    digest.update(_canonical_json(header))
    digest.update(b"\n")
    for member in memberships:
        payload: dict[str, str | int] = {
            "instrument": str(member.instrument_reference.instrument),
            "ordinal": member.ordinal,
            "open_timestamp": _utc_text(member.open_timestamp),
            "candle_checksum": member.canonical_checksum.hex(),
        }
        digest.update(_canonical_json(payload))
        digest.update(b"\n")
    return digest.digest()


class HistoricalDatasetSealingService:
    """Seal only a complete two-instrument 15-minute dataset under one lock."""

    def __init__(
        self,
        *,
        unit_of_work_factory: MarketDataImportUnitOfWorkFactory,
        clock: Clock,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock

    def seal(self, dataset_id: DatasetId) -> HistoricalDatasetRecord:
        """Validate exact coverage, compute identity and freeze membership."""
        with self._unit_of_work_factory() as unit:
            dataset = unit.datasets.get_for_update(dataset_id)
            memberships = unit.memberships.list_ordered(dataset_id)
            checkpoints = unit.checkpoints.list_for_dataset(dataset_id)
            self._validate_continuity(dataset, memberships, checkpoints)
            checksum = calculate_dataset_checksum(dataset, memberships)
            if dataset.status is HistoricalDatasetStatus.SEALED:
                if dataset.dataset_checksum != checksum:
                    raise DatasetNotSealableError(
                        "sealed dataset checksum differs from immutable membership"
                    )
                return dataset
            return unit.datasets.seal(
                dataset_id,
                checksum=checksum,
                candle_count=len(memberships),
                sealed_at=ensure_utc(self._clock.now(), "clock time"),
            )

    @staticmethod
    def _validate_continuity(
        dataset: HistoricalDatasetRecord,
        memberships: tuple[DatasetMembershipRecord, ...],
        checkpoints: tuple[ImportCheckpointRecord, ...],
    ) -> None:
        if dataset.status not in {
            HistoricalDatasetStatus.BUILDING,
            HistoricalDatasetStatus.VALIDATING,
            HistoricalDatasetStatus.SEALED,
        }:
            raise DatasetNotSealableError(
                f"dataset cannot be validated from status {dataset.status.value}"
            )
        expected_instruments = set(VERSION_ONE_IMPORT_INSTRUMENTS)
        checkpoint_instruments = {
            item.instrument_reference.instrument for item in checkpoints
        }
        if checkpoint_instruments != expected_instruments:
            raise DatasetNotSealableError("dataset must contain both fixed instruments")

        duration = dataset.requested_end - dataset.requested_start
        interval = dataset.interval.duration
        if duration % interval != timedelta(0):
            raise DatasetNotSealableError("dataset range is not interval aligned")
        expected_per_instrument = duration // interval
        if expected_per_instrument <= 0:
            raise DatasetNotSealableError("dataset range contains no candles")

        for checkpoint in checkpoints:
            if (
                checkpoint.state is not ImportCheckpointState.COMPLETE
                or checkpoint.next_open_time != dataset.requested_end
                or checkpoint.row_count != expected_per_instrument
            ):
                raise DatasetNotSealableError(
                    f"import checkpoint for {checkpoint.instrument_reference.instrument} "
                    "is incomplete or inconsistent"
                )

        if len(memberships) != expected_per_instrument * len(expected_instruments):
            raise DatasetNotSealableError("dataset membership count proves a gap")
        for instrument in VERSION_ONE_IMPORT_INSTRUMENTS:
            instrument_members = tuple(
                member
                for member in memberships
                if member.instrument_reference.instrument == instrument
            )
            if len(instrument_members) != expected_per_instrument:
                raise DatasetNotSealableError(
                    f"dataset membership for {instrument} is incomplete"
                )
            for expected_ordinal, member in enumerate(instrument_members):
                expected_open = dataset.requested_start + interval * expected_ordinal
                if (
                    member.ordinal != expected_ordinal
                    or member.open_timestamp != expected_open
                    or len(member.canonical_checksum) != 32
                ):
                    raise DatasetNotSealableError(
                        f"dataset membership for {instrument} is not continuous"
                    )


def _canonical_json(payload: Mapping[str, str | int]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _utc_text(value: datetime) -> str:
    checked = ensure_utc(value, "timestamp")
    return checked.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = [
    "DatasetNotSealableError",
    "HistoricalDatasetSealingService",
    "calculate_dataset_checksum",
]
