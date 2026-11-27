"""Monotonic UTC clock used only by deterministic historical replay."""

from dataclasses import dataclass
from datetime import datetime

from app.application.ports.clock import Clock
from app.domain.value_objects.time import ensure_utc


@dataclass(slots=True)
class SimulatedClock(Clock):
    """A controllable clock that can never move backwards."""

    _current: datetime

    def __post_init__(self) -> None:
        self._current = ensure_utc(self._current, "simulated clock time")

    def now(self) -> datetime:
        """Return the current simulated UTC instant."""
        return self._current

    def advance_to(self, event_time: datetime) -> None:
        """Advance monotonically to an exact event boundary."""
        checked = ensure_utc(event_time, "simulated event time")
        if checked < self._current:
            raise ValueError("simulated clock cannot move backwards")
        self._current = checked


__all__ = ["SimulatedClock"]
