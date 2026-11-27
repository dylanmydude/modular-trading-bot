"""Cooperative cancellation checked only at application-safe units."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from app.application.models.jobs import JobRecord
from app.domain.value_objects.identifiers import JobId
from app.infrastructure.repositories.jobs import JobLeaseLostError
from app.infrastructure.services.jobs import JobQueueService


class JobCancellationRequested(RuntimeError):
    """Raised at a safe checkpoint after a durable cancellation request."""

    def __init__(self, checkpoint_reference: dict[str, object] | None = None) -> None:
        super().__init__("job cancellation was requested")
        self.checkpoint_reference = checkpoint_reference


class JobLeaseLostAtCheckpoint(RuntimeError):
    """Stop domain work after a lease expires or is replaced."""


class CancellationCheckpoint:
    """Combine the database cancellation flag with heartbeat lease ownership."""

    def __init__(
        self,
        *,
        jobs: JobQueueService,
        job_id: JobId,
        lease_token: UUID,
        now: Callable[[], datetime],
        heartbeat_has_lost_lease: Callable[[], bool],
    ) -> None:
        self._jobs = jobs
        self._job_id = job_id
        self._lease_token = lease_token
        self._now = now
        self._heartbeat_has_lost_lease = heartbeat_has_lost_lease

    def __call__(
        self,
        checkpoint_reference: dict[str, object] | None = None,
    ) -> None:
        """Raise only between independently committed units of domain work."""
        if self._heartbeat_has_lost_lease():
            raise JobLeaseLostAtCheckpoint("heartbeat no longer owns the job lease")
        try:
            requested = self._jobs.cancellation_requested(
                job_id=self._job_id,
                lease_token=self._lease_token,
                now=self._now(),
            )
        except JobLeaseLostError as error:
            raise JobLeaseLostAtCheckpoint(str(error)) from error
        if requested:
            raise JobCancellationRequested(checkpoint_reference)


class JobCancellationService:
    """Record idempotent external cancellation requests."""

    def __init__(self, jobs: JobQueueService) -> None:
        self._jobs = jobs

    def request(self, *, job_id: JobId, requested_at: datetime) -> JobRecord:
        return self._jobs.request_cancellation(
            job_id=job_id,
            requested_at=requested_at,
        )


__all__ = [
    "CancellationCheckpoint",
    "JobCancellationRequested",
    "JobCancellationService",
    "JobLeaseLostAtCheckpoint",
]
