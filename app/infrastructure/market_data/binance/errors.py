"""Deterministic Binance public-data failure classification."""

from dataclasses import dataclass
from enum import StrEnum


class FailureCategory(StrEnum):
    """Stable operational categories used by later orchestration."""

    TIMEOUT = "timeout"
    CONNECTION = "connection"
    RATE_LIMIT = "rate_limit"
    IP_BAN = "ip_ban"
    SERVER = "server"
    CLIENT = "client"
    PAYLOAD = "payload"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class HttpFailureClassification:
    """Pure HTTP classification without retry side effects."""

    category: FailureCategory
    retryable: bool


def classify_http_status(status_code: int) -> HttpFailureClassification:
    """Classify Binance HTTP status deterministically."""
    if status_code == 418:
        return HttpFailureClassification(FailureCategory.IP_BAN, retryable=False)
    if status_code == 429:
        return HttpFailureClassification(FailureCategory.RATE_LIMIT, retryable=True)
    if status_code in {408, 425} or 500 <= status_code <= 599:
        return HttpFailureClassification(FailureCategory.SERVER, retryable=True)
    return HttpFailureClassification(FailureCategory.CLIENT, retryable=False)


class BinanceAdapterError(RuntimeError):
    """Base class for sanitised adapter failures."""

    category: FailureCategory
    retryable: bool

    def __init__(
        self,
        message: str,
        *,
        category: FailureCategory,
        retryable: bool,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.retryable = retryable


class BinanceTimeoutError(BinanceAdapterError):
    """The bounded timeout retry budget was exhausted."""

    def __init__(self, message: str = "Binance public-data request timed out") -> None:
        super().__init__(message, category=FailureCategory.TIMEOUT, retryable=True)


class BinanceConnectionError(BinanceAdapterError):
    """The bounded connection retry budget was exhausted."""

    def __init__(self, message: str = "Binance public-data connection failed") -> None:
        super().__init__(message, category=FailureCategory.CONNECTION, retryable=True)


class BinanceHttpError(BinanceAdapterError):
    """A non-success response with sanitised Binance details."""

    def __init__(
        self,
        *,
        status_code: int,
        source_code: int | None,
        source_message: str | None,
        classification: HttpFailureClassification,
    ) -> None:
        detail = f"; source code {source_code}" if source_code is not None else ""
        super().__init__(
            f"Binance public-data HTTP {status_code}{detail}",
            category=classification.category,
            retryable=classification.retryable,
        )
        self.status_code = status_code
        self.source_code = source_code
        self.source_message = source_message


class BinanceRateLimitError(BinanceHttpError):
    """A rate limit or IP-ban response, including provider retry timing."""

    def __init__(
        self,
        *,
        status_code: int,
        source_code: int | None,
        source_message: str | None,
        retry_after_seconds: int | None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            source_code=source_code,
            source_message=source_message,
            classification=classify_http_status(status_code),
        )
        self.retry_after_seconds = retry_after_seconds


class BinancePayloadError(BinanceAdapterError):
    """A successful response did not satisfy the documented payload contract."""

    def __init__(self, message: str) -> None:
        super().__init__(message, category=FailureCategory.PAYLOAD, retryable=False)


class BinanceIncompleteCandleError(BinancePayloadError):
    """A candle was requested as completed before its exact close boundary."""


class BinanceUnsupportedRequestError(BinanceAdapterError):
    """The request is outside the fixed version-one adapter scope."""

    def __init__(self, message: str) -> None:
        super().__init__(message, category=FailureCategory.UNSUPPORTED, retryable=False)
