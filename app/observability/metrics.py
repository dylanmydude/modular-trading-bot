"""Small in-process operational metrics read model."""

from __future__ import annotations

from collections import Counter
from threading import Lock


class MetricsRegistry:
    """Thread-safe counters exposed only through authenticated management reads."""

    def __init__(self) -> None:
        self._counters: Counter[str] = Counter()
        self._lock = Lock()

    def increment(self, name: str, value: int = 1) -> None:
        """Increment one bounded internal metric."""
        if value < 0:
            raise ValueError("metric increment must be non-negative")
        with self._lock:
            self._counters[name] += value

    def snapshot(self) -> dict[str, int]:
        """Return a stable sorted committed in-process snapshot."""
        with self._lock:
            return dict(sorted(self._counters.items()))


__all__ = ["MetricsRegistry"]
