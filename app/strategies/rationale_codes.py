"""Stable strategy rationale ordering."""

from collections.abc import Iterable

from app.domain.models.intents import RationaleCode

EXIT_RATIONALE_PRECEDENCE = (
    RationaleCode.EXIT_RISK_MANDATED,
    RationaleCode.EXIT_STOP_TRIGGERED,
    RationaleCode.EXIT_TARGET_TRIGGERED,
    RationaleCode.EXIT_CLOSE_BELOW_VWAP,
    RationaleCode.EXIT_EMA_BEARISH_CROSS,
    RationaleCode.EXIT_MAX_HOLDING_PERIOD,
)

NO_SIGNAL_RATIONALE_PRECEDENCE = (
    RationaleCode.NO_SIGNAL_INCOMPLETE_CANDLE,
    RationaleCode.NO_SIGNAL_DUPLICATE_CANDLE,
    RationaleCode.NO_SIGNAL_DATA_STALE,
    RationaleCode.NO_SIGNAL_DATA_GAP,
    RationaleCode.NO_SIGNAL_DATA_OUT_OF_ORDER,
    RationaleCode.NO_SIGNAL_WARMUP,
    RationaleCode.NO_SIGNAL_VWAP_UNDEFINED,
    RationaleCode.NO_SIGNAL_KILL_SWITCH,
    RationaleCode.NO_SIGNAL_POSITION_EXISTS,
    RationaleCode.NO_SIGNAL_PENDING_ENTRY,
    RationaleCode.NO_SIGNAL_EXIT_PENDING,
    RationaleCode.NO_SIGNAL_CLOSE_NOT_ABOVE_VWAP,
    RationaleCode.NO_SIGNAL_TREND,
    RationaleCode.NO_SIGNAL_VOLUME,
    RationaleCode.NO_SIGNAL_NO_EXIT_CONDITION,
)


def order_exit_rationales(codes: Iterable[RationaleCode]) -> tuple[RationaleCode, ...]:
    """Deduplicate exit reasons and apply the fixed primary precedence."""
    return _order(codes, EXIT_RATIONALE_PRECEDENCE)


def order_no_signal_rationales(
    codes: Iterable[RationaleCode],
) -> tuple[RationaleCode, ...]:
    """Deduplicate no-signal reasons and apply the fixed explanation precedence."""
    return _order(codes, NO_SIGNAL_RATIONALE_PRECEDENCE)


def _order(
    codes: Iterable[RationaleCode],
    precedence: tuple[RationaleCode, ...],
) -> tuple[RationaleCode, ...]:
    provided = frozenset(codes)
    unknown = provided.difference(precedence)
    if unknown:
        names = ", ".join(sorted(code.value for code in unknown))
        raise ValueError(f"rationale codes do not belong to this outcome: {names}")
    return tuple(code for code in precedence if code in provided)


__all__ = [
    "EXIT_RATIONALE_PRECEDENCE",
    "NO_SIGNAL_RATIONALE_PRECEDENCE",
    "RationaleCode",
    "order_exit_rationales",
    "order_no_signal_rationales",
]
