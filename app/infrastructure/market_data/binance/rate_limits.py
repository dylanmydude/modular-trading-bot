"""Binance response-budget metadata and bounded retry policy."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

import httpx

_USED_WEIGHT_HEADER = re.compile(r"^x-mbx-used-weight-(?P<window>[0-9]+[smhd])$", re.I)


@dataclass(frozen=True, slots=True, order=True)
class UsedWeight:
    """One Binance IP request-weight observation."""

    window: str
    used: int

    def __post_init__(self) -> None:
        if not self.window:
            raise ValueError("rate-limit window must not be empty")
        if self.used < 0:
            raise ValueError("used request weight must not be negative")


@dataclass(frozen=True, slots=True)
class RateLimitMetadata:
    """Non-secret rate information extracted from public response headers."""

    used_weights: tuple[UsedWeight, ...]
    retry_after_seconds: int | None


def parse_retry_after_seconds(headers: httpx.Headers) -> int | None:
    """Parse Binance's documented integer Retry-After seconds conservatively."""
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = int(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def extract_rate_limit_metadata(headers: httpx.Headers) -> RateLimitMetadata:
    """Extract all recognised request-weight windows in deterministic order."""
    weights: list[UsedWeight] = []
    for name, value in headers.multi_items():
        match = _USED_WEIGHT_HEADER.fullmatch(name)
        if match is None:
            continue
        try:
            used = int(value)
        except ValueError:
            continue
        if used >= 0:
            weights.append(UsedWeight(match.group("window").upper(), used))
    return RateLimitMetadata(
        used_weights=tuple(sorted(set(weights))),
        retry_after_seconds=parse_retry_after_seconds(headers),
    )


Sleeper = Callable[[timedelta], None]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded exponential retry policy with provider-delay support."""

    maximum_attempts: int = 3
    initial_delay: timedelta = timedelta(milliseconds=250)
    maximum_delay: timedelta = timedelta(seconds=15)

    def __post_init__(self) -> None:
        if self.maximum_attempts < 1:
            raise ValueError("maximum attempts must be at least one")
        if self.initial_delay < timedelta(0):
            raise ValueError("initial retry delay must not be negative")
        if self.maximum_delay < self.initial_delay:
            raise ValueError("maximum retry delay must not be below initial delay")

    def delay_after_failure(
        self,
        attempt_number: int,
        *,
        retry_after_seconds: int | None = None,
    ) -> timedelta | None:
        """Return a permitted delay, or no retry when budget/cap is exceeded."""
        if attempt_number < 1:
            raise ValueError("attempt number must be positive")
        if attempt_number >= self.maximum_attempts:
            return None
        if retry_after_seconds is not None:
            provider_delay = timedelta(seconds=retry_after_seconds)
            return provider_delay if provider_delay <= self.maximum_delay else None
        multiplier = 2 ** (attempt_number - 1)
        initial_microseconds = self.initial_delay // timedelta(microseconds=1)
        delay = timedelta(microseconds=initial_microseconds * multiplier)
        return min(delay, self.maximum_delay)
