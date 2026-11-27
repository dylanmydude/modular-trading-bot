"""Direct deterministic report generation for completed backtests."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from app.domain.value_objects.identifiers import RunId
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.reports import (
    ReportArtifactRecord,
    ReportArtifactStatus,
    SqlAlchemyCompletedBacktestReportReader,
    SqlAlchemyReportArtifactRepository,
)
from app.reporting.artifacts import ReportArtifactStore
from app.reporting.csv_report import render_csv
from app.reporting.html_report import render_html
from app.reporting.json_report import canonical_payload, render_json
from app.reporting.metrics import calculate_report
from app.reporting.read_models import CanonicalReport, ReportFormat


@dataclass(frozen=True, slots=True)
class GeneratedReport:
    """One available persisted artifact plus its shared logical report."""

    artifact: ReportArtifactRecord
    canonical_report: CanonicalReport
    content: bytes
    media_type: str


class BacktestReportingService:
    """Generate all formats from one committed-state read without trading writes."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        artifact_store: ReportArtifactStore,
    ) -> None:
        self._session_factory = session_factory
        self._store = artifact_store

    def generate(
        self,
        *,
        run_id: RunId,
        report_format: ReportFormat,
        created_at: datetime,
    ) -> GeneratedReport:
        """Generate or replay one stable logical artifact."""
        return self.generate_all(
            run_id=run_id,
            created_at=created_at,
            formats=(report_format,),
        )[0]

    def generate_all(
        self,
        *,
        run_id: RunId,
        created_at: datetime,
        formats: tuple[ReportFormat, ...] = tuple(ReportFormat),
    ) -> tuple[GeneratedReport, ...]:
        """Render ordered formats from exactly one canonical metrics calculation."""
        if not formats or len(formats) != len(set(formats)):
            raise ValueError("report formats must be non-empty and unique")
        ordered_formats = tuple(sorted(formats, key=lambda item: item.value))
        claims = self._claim_all(
            run_id=run_id,
            formats=ordered_formats,
            created_at=created_at,
        )
        logical_creation_time = min(record.created_at for record in claims)
        with self._session_factory() as session:
            source = SqlAlchemyCompletedBacktestReportReader(session).load(
                run_id,
                report_created_at=logical_creation_time,
            )
        report = calculate_report(source)
        metrics_summary = _metrics_summary(report)
        generated: list[GeneratedReport] = []
        for claim in claims:
            try:
                content = _render(report, claim.report_format)
                stored = self._store.put(
                    artifact_id=claim.artifact_id,
                    report_format=claim.report_format,
                    content=content,
                )
            except Exception as error:
                if claim.status is ReportArtifactStatus.GENERATING:
                    with self._session_factory() as session, session.begin():
                        SqlAlchemyReportArtifactRepository(session).fail(
                            claim,
                            failure_code="REPORT_RENDER_OR_STORAGE_FAILED",
                            failure_summary=type(error).__name__,
                            failed_at=logical_creation_time,
                        )
                raise
            if claim.status is ReportArtifactStatus.AVAILABLE and any(
                (
                    claim.content_checksum != sha256(content).digest(),
                    claim.content_length_bytes != len(content),
                    claim.storage_uri != stored.storage_uri,
                    claim.metrics_summary != metrics_summary,
                )
            ):
                raise RuntimeError("available report content differs from deterministic replay")
            with self._session_factory() as session, session.begin():
                artifact = SqlAlchemyReportArtifactRepository(session).finalise(
                    claim,
                    stored=stored,
                    metrics_summary=metrics_summary,
                    completed_at=logical_creation_time,
                )
            generated.append(
                GeneratedReport(
                    artifact=artifact,
                    canonical_report=report,
                    content=content,
                    media_type=claim.report_format.media_type,
                )
            )
        return tuple(generated)

    def _claim_all(
        self,
        *,
        run_id: RunId,
        formats: tuple[ReportFormat, ...],
        created_at: datetime,
    ) -> tuple[ReportArtifactRecord, ...]:
        claims: list[ReportArtifactRecord] = []
        with self._session_factory() as session, session.begin():
            repository = SqlAlchemyReportArtifactRepository(session)
            for report_format in formats:
                claims.append(
                    repository.claim(
                        run_id=run_id,
                        report_format=report_format,
                        created_at=created_at,
                    )
                )
        return tuple(claims)


def _render(report: CanonicalReport, report_format: ReportFormat) -> bytes:
    if report_format is ReportFormat.JSON:
        return render_json(report)
    if report_format is ReportFormat.CSV:
        return render_csv(report)
    if report_format is ReportFormat.STATIC_HTML:
        return render_html(report)
    raise ValueError(f"unsupported report format: {report_format}")


def _metrics_summary(report: CanonicalReport) -> dict[str, object]:
    payload = canonical_payload(report)
    return {
        "logical_report_checksum": report.logical_checksum.hex(),
        "metrics": payload["metrics"],
        "notice": payload["notice"],
        "report_schema_version": payload["report_schema_version"],
    }


__all__ = ["BacktestReportingService", "GeneratedReport"]
