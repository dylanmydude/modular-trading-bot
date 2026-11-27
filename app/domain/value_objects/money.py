"""Decimal-only trading value rules."""

from dataclasses import dataclass
from decimal import Decimal


def ensure_decimal(value: Decimal, field_name: str) -> Decimal:
    """Require a finite standard-library Decimal without coercion."""
    if not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return value


def ensure_non_negative_decimal(value: Decimal, field_name: str) -> Decimal:
    """Require a finite Decimal greater than or equal to zero."""
    checked = ensure_decimal(value, field_name)
    if checked < Decimal(0):
        raise ValueError(f"{field_name} must not be negative")
    return checked


def ensure_positive_decimal(value: Decimal, field_name: str) -> Decimal:
    """Require a finite Decimal strictly greater than zero."""
    checked = ensure_decimal(value, field_name)
    if checked <= Decimal(0):
        raise ValueError(f"{field_name} must be positive")
    return checked


def ensure_rate(value: Decimal, field_name: str) -> Decimal:
    """Require a decimal fraction in the inclusive range zero to one."""
    checked = ensure_non_negative_decimal(value, field_name)
    if checked > Decimal(1):
        raise ValueError(f"{field_name} must not exceed one")
    return checked


@dataclass(frozen=True, slots=True)
class Money:
    """Signed monetary amount."""

    value: Decimal

    def __post_init__(self) -> None:
        ensure_decimal(self.value, "money")


@dataclass(frozen=True, slots=True)
class Price:
    """Strictly positive price."""

    value: Decimal

    def __post_init__(self) -> None:
        ensure_positive_decimal(self.value, "price")


@dataclass(frozen=True, slots=True)
class Quantity:
    """Non-negative quantity or volume."""

    value: Decimal

    def __post_init__(self) -> None:
        ensure_non_negative_decimal(self.value, "quantity")


@dataclass(frozen=True, slots=True)
class Rate:
    """Exact rate represented as a decimal fraction."""

    value: Decimal

    def __post_init__(self) -> None:
        ensure_rate(self.value, "rate")
