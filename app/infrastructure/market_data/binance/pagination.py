"""Opaque Binance kline pagination for half-open UTC ranges."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.domain.value_objects.time import CandleInterval, ensure_utc
from app.infrastructure.market_data.binance.errors import BinancePayloadError

BINANCE_MAX_KLINE_LIMIT = 1_000
_CURSOR_PREFIX = "binance-klines-v1:"
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def datetime_to_milliseconds(value: datetime) -> int:
    """Convert UTC datetime to Unix milliseconds without binary floating point."""
    checked = ensure_utc(value, "timestamp")
    delta = checked - _UNIX_EPOCH
    total_microseconds = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    if total_microseconds % 1_000 != 0:
        raise ValueError("Binance timestamps must have millisecond precision")
    return total_microseconds // 1_000


def milliseconds_to_datetime(value: int) -> datetime:
    """Convert Unix milliseconds to an aware UTC datetime exactly."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("Binance timestamp must be an integer")
    return _UNIX_EPOCH + timedelta(milliseconds=value)


def encode_cursor(next_open_milliseconds: int) -> str:
    """Encode the next inclusive opening time as an adapter-owned cursor."""
    if next_open_milliseconds < 0:
        raise ValueError("cursor timestamp must not be negative")
    return f"{_CURSOR_PREFIX}{next_open_milliseconds}"


def decode_cursor(cursor: str) -> int:
    """Decode and validate the adapter-owned cursor."""
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise ValueError("invalid Binance kline cursor")
    raw_value = cursor.removeprefix(_CURSOR_PREFIX)
    if not raw_value.isascii() or not raw_value.isdecimal():
        raise ValueError("invalid Binance kline cursor timestamp")
    value = int(raw_value)
    if value < 0:
        raise ValueError("invalid Binance kline cursor timestamp")
    return value


@dataclass(frozen=True, slots=True)
class KlinePageWindow:
    """One bounded Binance request inside an application half-open range."""

    start_milliseconds: int
    end_exclusive_milliseconds: int
    limit: int
    interval: CandleInterval

    def __post_init__(self) -> None:
        if self.start_milliseconds < 0:
            raise ValueError("page start must not be negative")
        if self.end_exclusive_milliseconds <= self.start_milliseconds:
            raise ValueError("page end must be after page start")
        if not 1 <= self.limit <= BINANCE_MAX_KLINE_LIMIT:
            raise ValueError("Binance kline limit must be between 1 and 1000")
        if self.interval is not CandleInterval.FIFTEEN_MINUTES:
            raise ValueError("version one supports only 15-minute Binance klines")

    @property
    def query_parameters(self) -> dict[str, str | int]:
        """Return Binance's inclusive-end query without widening the range."""
        return {
            "interval": self.interval.value,
            "startTime": self.start_milliseconds,
            "endTime": self.end_exclusive_milliseconds - 1,
            "timeZone": "0",
            "limit": self.limit,
        }

    def next_cursor(
        self,
        *,
        returned_open_milliseconds: tuple[int, ...],
    ) -> str | None:
        """Advance from the last source row only when another page may exist."""
        if not returned_open_milliseconds:
            return None
        if tuple(sorted(returned_open_milliseconds)) != returned_open_milliseconds:
            raise BinancePayloadError("Binance kline page is not in chronological order")
        if len(set(returned_open_milliseconds)) != len(returned_open_milliseconds):
            raise BinancePayloadError("Binance kline page contains duplicate opening times")
        if len(returned_open_milliseconds) < self.limit:
            return None
        interval_milliseconds = self.interval.duration // timedelta(milliseconds=1)
        next_open = returned_open_milliseconds[-1] + interval_milliseconds
        if next_open >= self.end_exclusive_milliseconds:
            return None
        return encode_cursor(next_open)


def build_page_window(
    *,
    start: datetime,
    end: datetime,
    interval: CandleInterval,
    cursor: str | None,
    limit: int,
) -> KlinePageWindow:
    """Build one bounded request and reject cursors outside the caller's range."""
    start_milliseconds = datetime_to_milliseconds(start)
    end_milliseconds = datetime_to_milliseconds(end)
    if end_milliseconds <= start_milliseconds:
        raise ValueError("Binance kline range end must be after its start")
    page_start = decode_cursor(cursor) if cursor is not None else start_milliseconds
    if page_start < start_milliseconds or page_start >= end_milliseconds:
        raise ValueError("Binance kline cursor falls outside the requested range")
    return KlinePageWindow(
        start_milliseconds=page_start,
        end_exclusive_milliseconds=end_milliseconds,
        limit=limit,
        interval=interval,
    )
