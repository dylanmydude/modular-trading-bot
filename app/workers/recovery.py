"""Recovery of attempts abandoned after heartbeat lease expiry."""

from datetime import datetime

from app.application.models.jobs import JobRecord
from app.infrastructure.services.jobs import JobQueueService


class AbandonedJobRecovery:
    """Return expired general-worker jobs to bounded retry or failure."""

    def __init__(
        self,
        jobs: JobQueueService,
        *,
        batch_size: int = 100,
        paper_only: bool = False,
    ) -> None:
        if batch_size < 1:
            raise ValueError("recovery batch size must be positive")
        self._jobs = jobs
        self._batch_size = batch_size
        self._paper_only = paper_only

    def recover(self, *, now: datetime) -> tuple[JobRecord, ...]:
        recover = (
            self._jobs.recover_abandoned_paper
            if self._paper_only
            else self._jobs.recover_abandoned
        )
        return recover(now=now, limit=self._batch_size)


__all__ = ["AbandonedJobRecovery"]
