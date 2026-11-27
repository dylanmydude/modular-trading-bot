"""UTC time and candle-interval value rules."""

from datetime import datetime, timedelta
from enum import StrEnum


class CandleInterval(StrEnum):
    """Supported completed-candle intervals."""

    FIFTEEN_MINUTES = "15m"

    @property
    def duration(self) -> timedelta:
        """Return the exact interval duration."""
        return timedelta(minutes=15)


def ensure_utc(value: datetime, field_name: str) -> datetime:
    """Require an aware datetime whose offset is UTC."""
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ValueError(f"{field_name} must use UTC")
    return value


def ensure_candle_open_alignment(value: datetime, interval: CandleInterval) -> datetime:
    """Require an opening instant aligned to its candle interval."""
    checked = ensure_utc(value, "open timestamp")
    if interval is CandleInterval.FIFTEEN_MINUTES and (
        checked.minute % 15 != 0 or checked.second != 0 or checked.microsecond != 0
    ):
        raise ValueError("open timestamp must align to a 15-minute boundary")
    return checked
