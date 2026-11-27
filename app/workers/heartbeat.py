"""Independent heartbeat loop for one leased job attempt."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from threading import Event, Thread
from types import TracebackType
from uuid import UUID

from app.application.models.jobs import DEFAULT_HEARTBEAT_INTERVAL
from app.domain.value_objects.identifiers import JobId
from app.infrastructure.services.jobs import JobQueueService


class JobHeartbeat:
    """Extend a lease from fresh short transactions while work runs."""

    def __init__(
        self,
        *,
        jobs: JobQueueService,
        job_id: JobId,
        lease_token: UUID,
        now: Callable[[], datetime],
        interval: timedelta = DEFAULT_HEARTBEAT_INTERVAL,
    ) -> None:
        if interval <= timedelta(0):
            raise ValueError("heartbeat interval must be positive")
        self._jobs = jobs
        self._job_id = job_id
        self._lease_token = lease_token
        self._now = now
        self._interval_seconds = interval.total_seconds()
        self._stop = Event()
        self._lost = Event()
        self._thread: Thread | None = None

    @property
    def has_lost_lease(self) -> bool:
        """Return whether a heartbeat failed or was lease-token rejected."""
        return self._lost.is_set()

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("job heartbeat cannot be started twice")
        self._thread = Thread(
            target=self._run,
            name=f"job-heartbeat-{self._job_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self._interval_seconds + 1)

    def __enter__(self) -> JobHeartbeat:
        self.start()
        return self

    def __exit__(
        self,
        _exception_type: type[BaseException] | None,
        _exception: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.stop()

    def _run(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            try:
                self._jobs.heartbeat(
                    job_id=self._job_id,
                    lease_token=self._lease_token,
                    now=self._now(),
                )
            except Exception:
                self._lost.set()
                return


__all__ = ["JobHeartbeat"]
