"""Clock port for real and simulated orchestration."""

from datetime import datetime
from typing import Protocol


class Clock(Protocol):
    """Provide UTC time; simulated implementations may advance monotonically."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC instant."""
        ...

    def advance_to(self, event_time: datetime) -> None:
        """Advance a simulated clock or reject the operation for a real clock."""
        ...
