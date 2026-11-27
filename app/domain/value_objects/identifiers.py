"""Strongly typed domain identifiers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Self
from uuid import UUID, uuid4, uuid5


@dataclass(frozen=True, slots=True)
class DomainIdentifier:
    """Immutable UUID identifier with deterministic and random constructors."""

    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise TypeError("identifier value must be a UUID")
        if self.value.int == 0:
            raise ValueError("identifier value must not be the nil UUID")

    @classmethod
    def new(cls) -> Self:
        """Create a new application-generated identifier."""
        return cls(value=uuid4())

    @classmethod
    def from_string(cls, value: str) -> Self:
        """Parse an identifier without accepting non-string coercions."""
        if not isinstance(value, str):
            raise TypeError("identifier text must be a string")
        return cls(value=UUID(value))

    @classmethod
    def from_stable_key(cls, namespace: UUID, key: str) -> Self:
        """Derive a stable identifier for an idempotent domain key."""
        if not isinstance(namespace, UUID):
            raise TypeError("namespace must be a UUID")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("stable identifier key must be a non-empty string")
        return cls(value=uuid5(namespace, key))

    def __str__(self) -> str:
        return str(self.value)


class CandleId(DomainIdentifier):
    """Canonical candle identity."""

    __slots__ = ()


class ApplicationEventId(DomainIdentifier):
    """Append-only application-event identity."""

    __slots__ = ()


class ApprovedIntentId(DomainIdentifier):
    """Risk-approved intent identity, separate from its proposal."""

    __slots__ = ()


class AuditEventId(DomainIdentifier):
    """Authenticated audit-event identity."""

    __slots__ = ()


class ConfigurationId(DomainIdentifier):
    """Persisted immutable configuration identity."""

    __slots__ = ()


class CorrelationId(DomainIdentifier):
    """Cross-component correlation identity."""

    __slots__ = ()


class DatasetId(DomainIdentifier):
    """Historical dataset identity."""

    __slots__ = ()


class FillId(DomainIdentifier):
    """Complete simulated fill identity."""

    __slots__ = ()


class InstrumentRuleVersionId(DomainIdentifier):
    """Versioned instrument-rule identity."""

    __slots__ = ()


class IntentId(DomainIdentifier):
    """Proposed trade-intent identity."""

    __slots__ = ()


class JobId(DomainIdentifier):
    """Background-job identity."""

    __slots__ = ()


class LedgerEntryId(DomainIdentifier):
    """Append-only balance-ledger entry identity."""

    __slots__ = ()


class LedgerGroupId(DomainIdentifier):
    """Atomic group of related ledger movements."""

    __slots__ = ()


class OrderId(DomainIdentifier):
    """Simulated order identity."""

    __slots__ = ()


class PortfolioId(DomainIdentifier):
    """Paper-portfolio identity."""

    __slots__ = ()


class PortfolioSnapshotId(DomainIdentifier):
    """Immutable portfolio valuation snapshot identity."""

    __slots__ = ()


class PositionId(DomainIdentifier):
    """Position identity."""

    __slots__ = ()


class ProcessingCheckpointId(DomainIdentifier):
    """Compound close/open recovery-checkpoint identity."""

    __slots__ = ()


class ProcessingGuardId(DomainIdentifier):
    """Independent close- or open-processing guard identity."""

    __slots__ = ()


class ReportId(DomainIdentifier):
    """Report artefact identity."""

    __slots__ = ()


class RiskDecisionId(DomainIdentifier):
    """Independent deterministic risk-decision identity."""

    __slots__ = ()


class RunId(DomainIdentifier):
    """Backtest-run identity."""

    __slots__ = ()


class SessionId(DomainIdentifier):
    """Paper-session identity."""

    __slots__ = ()


class StrategyEvaluationId(DomainIdentifier):
    """Strategy-evaluation identity."""

    __slots__ = ()


type TradingContextId = RunId | SessionId


def trading_context_key(context_id: TradingContextId) -> str:
    """Return a type-discriminated stable key without changing run identities."""
    if isinstance(context_id, RunId):
        return str(context_id)
    if isinstance(context_id, SessionId):
        return f"session:{context_id}"
    raise TypeError("trading context must be a RunId or SessionId")
