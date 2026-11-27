"""Real UTC clock used only by current-data paper orchestration."""

from __future__ import annotations

from datetime import UTC, datetime
from time import sleep

from app.application.ports.clock import Clock
from app.domain.value_objects.time import ensure_utc


class RealUtcClock(Clock):
    """Read wall-clock UTC and wait without permitting synthetic advancement."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def advance_to(self, event_time: datetime) -> None:
        del event_time
        raise RuntimeError("a real paper clock cannot be advanced")

    def wait_until(self, event_time: datetime) -> None:
        """Wait in bounded chunks so process signals remain responsive."""
        target = ensure_utc(event_time, "paper wake time")
        while True:
            remaining = (target - self.now()).total_seconds()
            if remaining <= 0:
                return
            sleep(min(remaining, 1.0))


__all__ = ["RealUtcClock"]
