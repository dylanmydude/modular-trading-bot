"""Restartable page-by-page historical market-data import service."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256

from app.application.ports.clock import Clock
from app.application.ports.market_data import MarketDataProvider
from app.application.ports.market_data_persistence import (
    CandleMatch,
    CandleMatchKind,
    HistoricalDatasetRecord,
    HistoricalDatasetStatus,
    ImportCheckpointRecord,
    ImportCheckpointState,
    InstrumentReference,
    MarketDataImportUnitOfWork,
    MarketDataImportUnitOfWorkFactory,
    ObservationPayload,
    SourceObservation,
    SourceObservationOutcome,
)
from app.domain.models.market_data import (
    BTC_USDT,
    ETH_USDT,
    CompletedCandle,
    InstrumentId,
)
from app.domain.services.candle_validation import (
    CandleSequenceAssessment,
    CandleValidationCode,
    CanonicalCandleCandidate,
    CanonicalCandleValidator,
    assess_candle_sequence,
    canonical_candle_checksum,
    canonical_candle_payload,
)
from app.domain.value_objects.identifiers import DatasetId, JobId
from app.domain.value_objects.time import (
    CandleInterval,
    ensure_candle_open_alignment,
    ensure_utc,
)

VERSION_ONE_IMPORT_INSTRUMENTS = (BTC_USDT, ETH_USDT)


class PageImportStatus(StrEnum):
    """Outcome of one bounded import-page attempt."""

    IMPORTED = "IMPORTED"
    COMPLETE = "COMPLETE"
    BLOCKED = "BLOCKED"
    ALREADY_SEALED = "ALREADY_SEALED"


class HistoricalImportError(RuntimeError):
    """Base class for deterministic import workflow failures."""


class HistoricalImportBlockedError(HistoricalImportError):
    """Validation evidence was committed and the cursor remained in place."""


class HistoricalImportConcurrencyError(HistoricalImportError):
    """Another importer changed the cursor while the public page was fetched."""


@dataclass(frozen=True, slots=True)
class HistoricalImportRequest:
    """Stable job input for creating or resuming one two-instrument dataset."""

    dataset_key: str
    requested_start: datetime
    requested_end: datetime
    job_id: JobId

    def __post_init__(self) -> None:
        if not isinstance(self.dataset_key, str) or not self.dataset_key.strip():
            raise ValueError("dataset key must be a non-empty string")
        ensure_candle_open_alignment(
            self.requested_start,
            CandleInterval.FIFTEEN_MINUTES,
        )
        ensure_candle_open_alignment(
            self.requested_end,
            CandleInterval.FIFTEEN_MINUTES,
        )
        if self.requested_end <= self.requested_start:
            raise ValueError("historical import end must be after start")
        if not isinstance(self.job_id, JobId):
            raise TypeError("historical import requires a JobId")


@dataclass(frozen=True, slots=True)
class PageImportResult:
    """Committed result for exactly one instrument page."""

    dataset_id: DatasetId
    instrument: InstrumentId
    status: PageImportStatus
    checkpoint: ImportCheckpointRecord
    inserted_candles: int
    reused_candles: int
    duplicate_rows: int
    validation_codes: tuple[str, ...]


class HistoricalMarketDataImportService:
    """Fetch outside transactions and commit each validated page atomically."""

    def __init__(
        self,
        *,
        market_data_provider: MarketDataProvider,
        unit_of_work_factory: MarketDataImportUnitOfWorkFactory,
        clock: Clock,
        validator: CanonicalCandleValidator | None = None,
    ) -> None:
        self._market_data_provider = market_data_provider
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock
        self._validator = validator or CanonicalCandleValidator()

    def prepare_dataset(self, request: HistoricalImportRequest) -> HistoricalDatasetRecord:
        """Create/reuse the dataset, checkpoints and current public rule versions."""
        rules = tuple(
            self._market_data_provider.get_instrument_rules(instrument)
            for instrument in VERSION_ONE_IMPORT_INSTRUMENTS
        )
        now = self._now()
        with self._unit_of_work_factory() as unit:
            dataset = unit.datasets.add_or_get(
                dataset_key=request.dataset_key,
                requested_start=request.requested_start,
                requested_end=request.requested_end,
                interval=CandleInterval.FIFTEEN_MINUTES,
                created_at=now,
            )
            if dataset.status is HistoricalDatasetStatus.FAILED:
                raise HistoricalImportError("a failed dataset cannot resume")
            for instrument, instrument_rules in zip(
                VERSION_ONE_IMPORT_INSTRUMENTS,
                rules,
                strict=True,
            ):
                reference = unit.instruments.require(instrument)
                unit.instrument_rules.add_or_get(reference, instrument_rules)
                unit.checkpoints.add_or_get(
                    dataset.dataset_id,
                    reference,
                    requested_start=request.requested_start,
                    updated_at=now,
                )
            return dataset

    def run(
        self,
        request: HistoricalImportRequest,
        *,
        safe_checkpoint_hook: Callable[[], None] | None = None,
    ) -> HistoricalDatasetRecord:
        """Resume every instrument until complete or a committed validation block."""
        dataset = self.prepare_dataset(request)
        if dataset.status is HistoricalDatasetStatus.SEALED:
            return dataset
        for instrument in VERSION_ONE_IMPORT_INSTRUMENTS:
            while True:
                result = self.import_next_page(
                    dataset.dataset_id,
                    instrument=instrument,
                    job_id=request.job_id,
                )
                if safe_checkpoint_hook is not None:
                    safe_checkpoint_hook()
                if result.status in {
                    PageImportStatus.COMPLETE,
                    PageImportStatus.ALREADY_SEALED,
                }:
                    break
                if result.status is PageImportStatus.BLOCKED:
                    codes = ",".join(result.validation_codes)
                    raise HistoricalImportBlockedError(
                        f"historical import paused for {instrument}: {codes}"
                    )
        with self._unit_of_work_factory() as unit:
            return unit.datasets.get(dataset.dataset_id)

    def import_next_page(
        self,
        dataset_id: DatasetId,
        *,
        instrument: InstrumentId,
        job_id: JobId,
    ) -> PageImportResult:
        """Fetch and commit at most one provider page for one exact cursor."""
        dataset, _reference, checkpoint = self._read_target(dataset_id, instrument)
        if dataset.status is HistoricalDatasetStatus.SEALED:
            return self._terminal_result(
                dataset_id,
                instrument,
                checkpoint,
                PageImportStatus.ALREADY_SEALED,
            )
        if dataset.status is not HistoricalDatasetStatus.BUILDING:
            raise HistoricalImportError(
                f"dataset cannot import pages from status {dataset.status.value}"
            )
        if checkpoint.state is ImportCheckpointState.COMPLETE:
            return self._terminal_result(
                dataset_id,
                instrument,
                checkpoint,
                PageImportStatus.COMPLETE,
            )

        page = self._market_data_provider.get_completed_candles(
            instrument,
            dataset.interval,
            checkpoint.next_open_time,
            dataset.requested_end,
        )
        observed_at = self._now()
        validated = self._validate_page(page.candles, observed_at=observed_at)
        require_full_range = page.next_cursor is None
        assessment = assess_candle_sequence(
            validated,
            expected_start=checkpoint.next_open_time,
            expected_end=dataset.requested_end,
            interval=dataset.interval,
            require_full_range=require_full_range,
        )
        unique_candles = self._deduplicate_identical(validated)
        blocking_codes = tuple(
            code
            for code in assessment.validation_codes
            if code is not CandleValidationCode.IDENTICAL_DUPLICATE
        )

        with self._unit_of_work_factory() as unit:
            locked_dataset = unit.datasets.get_for_update(dataset_id)
            locked_reference = unit.instruments.require(instrument)
            locked_checkpoint = unit.checkpoints.get_for_update(
                dataset_id,
                locked_reference,
            )
            self._verify_fetched_cursor(
                dataset,
                checkpoint,
                locked_dataset,
                locked_checkpoint,
            )

            if blocking_codes:
                self._record_blocked_page(
                    unit,
                    dataset=locked_dataset,
                    reference=locked_reference,
                    checkpoint=locked_checkpoint,
                    candles=validated,
                    assessment=assessment,
                    blocking_codes=blocking_codes,
                    job_id=job_id,
                    observed_at=observed_at,
                )
                paused = unit.checkpoints.pause(
                    locked_checkpoint,
                    expected_next_open_time=checkpoint.next_open_time,
                    error_code=blocking_codes[0].value,
                    updated_at=observed_at,
                )
                return PageImportResult(
                    dataset_id=dataset_id,
                    instrument=instrument,
                    status=PageImportStatus.BLOCKED,
                    checkpoint=paused,
                    inserted_candles=0,
                    reused_candles=0,
                    duplicate_rows=assessment.duplicate_count,
                    validation_codes=tuple(code.value for code in blocking_codes),
                )

            matches = unit.candles.classify(locked_reference, unique_candles)
            conflicting = tuple(
                match for match in matches if match.kind is CandleMatchKind.CONFLICT
            )
            if conflicting:
                self._record_storage_conflict(
                    unit,
                    reference=locked_reference,
                    matches=matches,
                    job_id=job_id,
                    observed_at=observed_at,
                )
                paused = unit.checkpoints.pause(
                    locked_checkpoint,
                    expected_next_open_time=checkpoint.next_open_time,
                    error_code=CandleValidationCode.CONFLICTING_CANDLE.value,
                    updated_at=observed_at,
                )
                return PageImportResult(
                    dataset_id=dataset_id,
                    instrument=instrument,
                    status=PageImportStatus.BLOCKED,
                    checkpoint=paused,
                    inserted_candles=0,
                    reused_candles=0,
                    duplicate_rows=assessment.duplicate_count,
                    validation_codes=(CandleValidationCode.CONFLICTING_CANDLE.value,),
                )

            unit.candles.insert_new(
                locked_reference,
                matches,
                ingested_at=observed_at,
            )
            for match in matches:
                unit.observations.add(
                    self._observation_for_match(
                        locked_reference,
                        match,
                        job_id=job_id,
                        observed_at=observed_at,
                    )
                )
            unit.memberships.add(
                dataset_id,
                locked_reference,
                matches,
                dataset_start=dataset.requested_start,
                added_at=observed_at,
            )
            last_open = unique_candles[-1].open_timestamp
            next_open = last_open + dataset.interval.duration
            complete = next_open == dataset.requested_end
            advanced = unit.checkpoints.advance(
                locked_checkpoint,
                expected_next_open_time=checkpoint.next_open_time,
                next_open_time=next_open,
                last_persisted_open_time=last_open,
                persisted_rows=len(unique_candles),
                complete=complete,
                updated_at=observed_at,
            )
            inserted = sum(match.kind is CandleMatchKind.NEW for match in matches)
            reused = sum(match.kind is CandleMatchKind.IDENTICAL for match in matches)
            return PageImportResult(
                dataset_id=dataset_id,
                instrument=instrument,
                status=(PageImportStatus.COMPLETE if complete else PageImportStatus.IMPORTED),
                checkpoint=advanced,
                inserted_candles=inserted,
                reused_candles=reused,
                duplicate_rows=assessment.duplicate_count,
                validation_codes=tuple(
                    code.value for code in assessment.validation_codes
                ),
            )

    def _read_target(
        self,
        dataset_id: DatasetId,
        instrument: InstrumentId,
    ) -> tuple[HistoricalDatasetRecord, InstrumentReference, ImportCheckpointRecord]:
        with self._unit_of_work_factory() as unit:
            dataset = unit.datasets.get(dataset_id)
            reference = unit.instruments.require(instrument)
            checkpoint = unit.checkpoints.get(dataset_id, reference)
            return dataset, reference, checkpoint

    def _validate_page(
        self,
        candles: tuple[CompletedCandle, ...],
        *,
        observed_at: datetime,
    ) -> tuple[CompletedCandle, ...]:
        validated: list[CompletedCandle] = []
        for candle in candles:
            result = self._validator.validate(
                CanonicalCandleCandidate.from_completed_candle(candle),
                observed_at=observed_at,
            )
            if not result.is_valid or result.candle is None:
                codes = ",".join(code.value for code in result.validation_codes)
                raise HistoricalImportBlockedError(
                    f"provider returned a non-canonical completed candle: {codes}"
                )
            validated.append(result.candle)
        return tuple(validated)

    @staticmethod
    def _deduplicate_identical(
        candles: tuple[CompletedCandle, ...],
    ) -> tuple[CompletedCandle, ...]:
        unique: list[CompletedCandle] = []
        seen: dict[datetime, bytes] = {}
        for candle in candles:
            checksum = canonical_candle_checksum(candle)
            existing = seen.get(candle.open_timestamp)
            if existing is None:
                seen[candle.open_timestamp] = checksum
                unique.append(candle)
            elif existing != checksum:
                return candles
        return tuple(unique)

    @staticmethod
    def _verify_fetched_cursor(
        fetched_dataset: HistoricalDatasetRecord,
        fetched_checkpoint: ImportCheckpointRecord,
        locked_dataset: HistoricalDatasetRecord,
        locked_checkpoint: ImportCheckpointRecord,
    ) -> None:
        if (
            locked_dataset.status is not HistoricalDatasetStatus.BUILDING
            or locked_dataset.requested_start != fetched_dataset.requested_start
            or locked_dataset.requested_end != fetched_dataset.requested_end
            or locked_checkpoint.next_open_time != fetched_checkpoint.next_open_time
            or locked_checkpoint.lock_version != fetched_checkpoint.lock_version
        ):
            raise HistoricalImportConcurrencyError(
                "dataset or checkpoint changed while the public page was fetched"
            )

    def _record_blocked_page(
        self,
        unit: MarketDataImportUnitOfWork,
        *,
        dataset: HistoricalDatasetRecord,
        reference: InstrumentReference,
        checkpoint: ImportCheckpointRecord,
        candles: tuple[CompletedCandle, ...],
        assessment: CandleSequenceAssessment,
        blocking_codes: tuple[CandleValidationCode, ...],
        job_id: JobId,
        observed_at: datetime,
    ) -> None:
        outcome = (
            SourceObservationOutcome.CONFLICT
            if CandleValidationCode.CONFLICTING_CANDLE in blocking_codes
            else SourceObservationOutcome.INVALID
        )
        for candle in candles:
            payload = canonical_candle_payload(candle)
            unit.observations.add(
                SourceObservation(
                    instrument_reference=reference,
                    observed_open_time=candle.open_timestamp,
                    canonical_candle_id=None,
                    outcome=outcome,
                    payload=payload,
                    payload_checksum=canonical_candle_checksum(candle),
                    validation_codes=tuple(code.value for code in blocking_codes),
                    job_id=job_id,
                    observed_at=observed_at,
                )
            )
        evidence = self._page_failure_payload(
            dataset=dataset,
            checkpoint=checkpoint,
            assessment=assessment,
            blocking_codes=blocking_codes,
        )
        unit.observations.add(
            SourceObservation(
                instrument_reference=reference,
                observed_open_time=assessment.first_problem_open_time,
                canonical_candle_id=None,
                outcome=outcome,
                payload=evidence,
                payload_checksum=self._payload_checksum(evidence),
                validation_codes=tuple(code.value for code in blocking_codes),
                job_id=job_id,
                observed_at=observed_at,
            )
        )

    @staticmethod
    def _record_storage_conflict(
        unit: MarketDataImportUnitOfWork,
        *,
        reference: InstrumentReference,
        matches: tuple[CandleMatch, ...],
        job_id: JobId,
        observed_at: datetime,
    ) -> None:
        for match in matches:
            payload = canonical_candle_payload(match.candle)
            is_conflict = match.kind is CandleMatchKind.CONFLICT
            unit.observations.add(
                SourceObservation(
                    instrument_reference=reference,
                    observed_open_time=match.candle.open_timestamp,
                    canonical_candle_id=(
                        match.canonical_candle_id if is_conflict else None
                    ),
                    outcome=(
                        SourceObservationOutcome.CONFLICT
                        if is_conflict
                        else SourceObservationOutcome.INVALID
                    ),
                    payload=payload,
                    payload_checksum=canonical_candle_checksum(match.candle),
                    validation_codes=(CandleValidationCode.CONFLICTING_CANDLE.value,),
                    job_id=job_id,
                    observed_at=observed_at,
                )
            )

    @staticmethod
    def _observation_for_match(
        reference: InstrumentReference,
        match: CandleMatch,
        *,
        job_id: JobId,
        observed_at: datetime,
    ) -> SourceObservation:
        if match.kind is CandleMatchKind.CONFLICT:
            raise ValueError("a conflict cannot be recorded as an accepted page")
        return SourceObservation(
            instrument_reference=reference,
            observed_open_time=match.candle.open_timestamp,
            canonical_candle_id=match.canonical_candle_id,
            outcome=(
                SourceObservationOutcome.ACCEPTED
                if match.kind is CandleMatchKind.NEW
                else SourceObservationOutcome.IDENTICAL_DUPLICATE
            ),
            payload=canonical_candle_payload(match.candle),
            payload_checksum=canonical_candle_checksum(match.candle),
            validation_codes=(),
            job_id=job_id,
            observed_at=observed_at,
        )

    @staticmethod
    def _page_failure_payload(
        *,
        dataset: HistoricalDatasetRecord,
        checkpoint: ImportCheckpointRecord,
        assessment: CandleSequenceAssessment,
        blocking_codes: tuple[CandleValidationCode, ...],
    ) -> ObservationPayload:
        return {
            "evidence_type": "PAGE_VALIDATION_FAILURE",
            "dataset_id": str(dataset.dataset_id),
            "instrument": str(checkpoint.instrument_reference.instrument),
            "expected_open_time": HistoricalMarketDataImportService._utc_text(
                checkpoint.next_open_time
            ),
            "problem_open_time": (
                HistoricalMarketDataImportService._utc_text(
                    assessment.first_problem_open_time
                )
                if assessment.first_problem_open_time is not None
                else "UNKNOWN"
            ),
            "validation_codes": ",".join(code.value for code in blocking_codes),
        }

    @staticmethod
    def _payload_checksum(payload: ObservationPayload) -> bytes:
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return sha256(canonical).digest()

    @staticmethod
    def _utc_text(value: datetime) -> str:
        checked = ensure_utc(value, "timestamp")
        return checked.astimezone(UTC).isoformat(timespec="microseconds").replace(
            "+00:00",
            "Z",
        )

    def _now(self) -> datetime:
        return ensure_utc(self._clock.now(), "clock time")

    @staticmethod
    def _terminal_result(
        dataset_id: DatasetId,
        instrument: InstrumentId,
        checkpoint: ImportCheckpointRecord,
        status: PageImportStatus,
    ) -> PageImportResult:
        return PageImportResult(
            dataset_id=dataset_id,
            instrument=instrument,
            status=status,
            checkpoint=checkpoint,
            inserted_candles=0,
            reused_candles=0,
            duplicate_rows=0,
            validation_codes=(),
        )


__all__ = [
    "VERSION_ONE_IMPORT_INSTRUMENTS",
    "HistoricalImportBlockedError",
    "HistoricalImportConcurrencyError",
    "HistoricalImportError",
    "HistoricalImportRequest",
    "HistoricalMarketDataImportService",
    "PageImportResult",
    "PageImportStatus",
]
