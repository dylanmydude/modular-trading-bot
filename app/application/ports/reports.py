"""Deterministic report generation port."""

from typing import Protocol

from app.domain.models.state import ReportArtifact, ReportFormat
from app.domain.value_objects.identifiers import RunId


class ReportGenerator(Protocol):
    """Generate one supported immutable report artefact."""

    def generate(
        self,
        run_id: RunId,
        report_format: ReportFormat,
        committed_run_data: bytes,
    ) -> ReportArtifact:
        """Produce deterministic report metadata and an artefact reference."""
        ...
