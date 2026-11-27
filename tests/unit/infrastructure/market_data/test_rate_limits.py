"""Tests for rate-limit metadata and bounded retry policy."""

from datetime import timedelta

import httpx

from app.infrastructure.market_data.binance.errors import (
    FailureCategory,
    classify_http_status,
)
from app.infrastructure.market_data.binance.rate_limits import (
    RetryPolicy,
    UsedWeight,
    extract_rate_limit_metadata,
)


def test_binance_request_weight_and_retry_after_headers_are_parsed() -> None:
    metadata = extract_rate_limit_metadata(
        httpx.Headers(
            {
                "X-MBX-USED-WEIGHT-1M": "17",
                "X-MBX-USED-WEIGHT-1D": "300",
                "Retry-After": "2",
            }
        )
    )

    assert metadata.used_weights == (
        UsedWeight(window="1D", used=300),
        UsedWeight(window="1M", used=17),
    )
    assert metadata.retry_after_seconds == 2


def test_http_status_classification_is_deterministic() -> None:
    assert classify_http_status(429).category is FailureCategory.RATE_LIMIT
    assert classify_http_status(429).retryable is True
    assert classify_http_status(418).category is FailureCategory.IP_BAN
    assert classify_http_status(418).retryable is False
    assert classify_http_status(503).category is FailureCategory.SERVER
    assert classify_http_status(400).retryable is False


def test_retry_policy_is_bounded_and_honours_provider_delay() -> None:
    policy = RetryPolicy(
        maximum_attempts=3,
        initial_delay=timedelta(milliseconds=250),
        maximum_delay=timedelta(seconds=3),
    )

    assert policy.delay_after_failure(1) == timedelta(milliseconds=250)
    assert policy.delay_after_failure(2) == timedelta(milliseconds=500)
    assert policy.delay_after_failure(3) is None
    assert policy.delay_after_failure(1, retry_after_seconds=2) == timedelta(seconds=2)
    assert policy.delay_after_failure(1, retry_after_seconds=4) is None
