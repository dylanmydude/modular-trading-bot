"""Versioned durable storage for deterministic report bytes."""

import os
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from app.domain.value_objects.identifiers import ReportId
from app.reporting.read_models import REPORT_SCHEMA_VERSION, ReportFormat


class ArtifactStorageError(RuntimeError):
    """Raised when durable bytes conflict with their content address."""


@dataclass(frozen=True, slots=True)
class StoredReportArtifact:
    """Durable output facts persisted after file placement."""

    storage_uri: str
    content_checksum: bytes
    content_length_bytes: int


class ReportArtifactStore(Protocol):
    """Durable placement boundary used before database finalisation."""

    def put(
        self,
        *,
        artifact_id: ReportId,
        report_format: ReportFormat,
        content: bytes,
    ) -> StoredReportArtifact:
        """Place deterministic bytes and return immutable storage facts."""
        ...


class LocalReportArtifactStore:
    """Atomic local storage with versioned, content-addressed paths."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def put(
        self,
        *,
        artifact_id: ReportId,
        report_format: ReportFormat,
        content: bytes,
    ) -> StoredReportArtifact:
        checksum = sha256(content).digest()
        relative = Path(
            f"v{REPORT_SCHEMA_VERSION}",
            str(artifact_id),
            f"{checksum.hex()}.{report_format.extension}",
        )
        destination = self._root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if destination.read_bytes() != content:
                raise ArtifactStorageError("stored report checksum path conflicts")
        else:
            with NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=".report-",
                delete=False,
            ) as temporary:
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            try:
                os.replace(temporary_path, destination)
            finally:
                if temporary_path.exists():
                    temporary_path.unlink()
        return StoredReportArtifact(
            storage_uri=destination.as_uri(),
            content_checksum=checksum,
            content_length_bytes=len(content),
        )


__all__ = [
    "ArtifactStorageError",
    "LocalReportArtifactStore",
    "ReportArtifactStore",
    "StoredReportArtifact",
]
