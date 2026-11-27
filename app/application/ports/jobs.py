"""PostgreSQL-backed job repository contract without implementation."""

from datetime import datetime
from typing import Protocol

from app.domain.models.state import Job
from app.domain.value_objects.identifiers import JobId


class JobRepository(Protocol):
    """Enqueue, claim and transition durable jobs idempotently."""

    def enqueue(
        self,
        job_type: str,
        unique_job_key: str,
        payload: bytes,
        priority: int,
        available_at: datetime,
        maximum_attempts: int,
    ) -> Job:
        """Create or return one logical job."""
        ...

    def claim_next(self, worker_id: str, now: datetime) -> Job | None:
        """Safely claim the next available job through a short transaction."""
        ...

    def heartbeat(self, job_id: JobId, lease_token: str, now: datetime) -> Job:
        """Extend an active attempt when its lease identity still matches."""
        ...

    def request_cancellation(self, job_id: JobId, requested_at: datetime) -> Job:
        """Record cooperative cancellation idempotently."""
        ...
