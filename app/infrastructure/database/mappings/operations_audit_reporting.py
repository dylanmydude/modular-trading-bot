"""Reconciliation, safety, audit, application-event and report mappings."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base
from app.infrastructure.database.types import TIMESTAMPTZ, UUID_TYPE


class ReconciliationRunRow(Base):
    """Comparison of authoritative facts and portfolio projections."""

    __tablename__ = "reconciliation_runs"
    __table_args__ = (
        UniqueConstraint("reconciliation_key", name="uq_reconciliation_runs_key"),
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint(
            "trigger_type IN ('STARTUP','BOUNDARY','FINAL','MANUAL','MISMATCH_RECHECK')",
            name="valid_trigger",
        ),
        CheckConstraint(
            "status IN ('PENDING','RUNNING','MATCHED','MISMATCH','FAILED','CANCELLED')",
            name="valid_status",
        ),
        CheckConstraint("ledger_cut_sequence >= 0", name="nonnegative_ledger_cut"),
        CheckConstraint(
            "status NOT IN ('MATCHED','MISMATCH') OR "
            "(expected_checksum IS NOT NULL AND observed_checksum IS NOT NULL "
            "AND completed_at IS NOT NULL)",
            name="completed_comparison_shape",
        ),
        CheckConstraint(
            "expected_checksum IS NULL OR octet_length(expected_checksum) = 32",
            name="expected_checksum_length",
        ),
        CheckConstraint(
            "observed_checksum IS NULL OR octet_length(observed_checksum) = 32",
            name="observed_checksum_length",
        ),
        CheckConstraint("status <> 'FAILED' OR failure_code IS NOT NULL", name="failed_has_code"),
        Index("ix_reconciliation_runs_portfolio_created", "portfolio_id", text("created_at DESC")),
        Index("ix_reconciliation_runs_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    reconciliation_key: Mapped[str] = mapped_column(Text, nullable=False)
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    trigger_type: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    ledger_cut_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expected_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    observed_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    failure_code: Mapped[str | None] = mapped_column(Text)
    failure_summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class ReconciliationDiscrepancyRow(Base):
    """One immutable mismatch finding with an audited resolution projection."""

    __tablename__ = "reconciliation_discrepancies"
    __table_args__ = (
        UniqueConstraint(
            "reconciliation_run_id", "discrepancy_key", name="uq_reconciliation_discrepancies_key"
        ),
        CheckConstraint("severity IN ('INFO','WARNING','CRITICAL')", name="valid_severity"),
        CheckConstraint(
            "status IN ('OPEN','ACKNOWLEDGED','RESOLVED','ACCEPTED')", name="valid_status"
        ),
        CheckConstraint(
            "status NOT IN ('RESOLVED','ACCEPTED') OR "
            "(resolution_code IS NOT NULL AND resolution_summary IS NOT NULL "
            "AND resolution_audit_event_id IS NOT NULL AND resolved_at IS NOT NULL)",
            name="resolution_shape",
        ),
        Index(
            "ix_reconciliation_discrepancies_status_severity_created",
            "status",
            "severity",
            "created_at",
        ),
        Index("ix_reconciliation_discrepancies_entity", "entity_type", "entity_id"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    reconciliation_run_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("reconciliation_runs.id", ondelete="RESTRICT"), nullable=False
    )
    discrepancy_key: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[UUID | None] = mapped_column(UUID_TYPE)
    field_name: Mapped[str] = mapped_column(Text, nullable=False)
    expected_value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    observed_value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    resolution_code: Mapped[str | None] = mapped_column(Text)
    resolution_summary: Mapped[str | None] = mapped_column(Text)
    resolution_audit_event_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "audit_events.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_discrepancy_resolution_audit",
        ),
    )
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class KillSwitchEventRow(Base):
    """Append-only authority for durable portfolio kill-switch state."""

    __tablename__ = "kill_switch_events"
    __table_args__ = (
        UniqueConstraint("event_sequence", name="uq_kill_switch_events_sequence"),
        UniqueConstraint(
            "portfolio_id",
            "activation_cycle_id",
            "event_type",
            name="uq_kill_switch_events_cycle_type",
        ),
        Index(
            "uq_kill_switch_events_activation",
            "portfolio_id",
            "activation_cycle_id",
            unique=True,
            postgresql_where=text("event_type = 'ACTIVATED'"),
        ),
        CheckConstraint(
            "event_type IN ('ACTIVATED','ACKNOWLEDGED','RESET_REQUESTED',"
            "'RESET_APPROVED','RESET_REJECTED')",
            name="valid_event_type",
        ),
        CheckConstraint(
            "source IN ('MANUAL_API','RISK','RECONCILIATION','DATA_QUALITY','SYSTEM')",
            name="valid_source",
        ),
        CheckConstraint(
            "event_type = 'ACTIVATED' OR related_event_id IS NOT NULL", name="followup_has_relation"
        ),
        CheckConstraint(
            "source <> 'MANUAL_API' OR audit_event_id IS NOT NULL", name="manual_has_audit"
        ),
        Index(
            "ix_kill_switch_events_portfolio_sequence", "portfolio_id", text("event_sequence DESC")
        ),
        Index("ix_kill_switch_events_cycle_sequence", "activation_cycle_id", "event_sequence"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    event_sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    activation_cycle_id: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str] = mapped_column(Text, nullable=False)
    automatic_trigger_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    safety_check_results: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    related_event_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("kill_switch_events.id", ondelete="RESTRICT")
    )
    audit_event_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "audit_events.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_kill_switch_audit_event",
        ),
    )
    occurred_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class AuditEventRow(Base):
    """Append-only authenticated management and security evidence."""

    __tablename__ = "audit_events"
    __table_args__ = (
        UniqueConstraint("audit_sequence", name="uq_audit_events_sequence"),
        UniqueConstraint(
            "actor_type",
            "actor_id",
            "idempotency_key",
            "event_type",
            name="uq_audit_events_actor_idempotency",
        ),
        CheckConstraint("outcome IN ('SUCCEEDED','REJECTED','FAILED')", name="valid_outcome"),
        CheckConstraint(
            "source_address_hash IS NULL OR octet_length(source_address_hash) = 32",
            name="source_hash_length",
        ),
        Index("ix_audit_events_target", "target_type", "target_id"),
        Index("ix_audit_events_correlation", "correlation_id"),
        Index("ix_audit_events_occurred", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    audit_sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    correlation_id: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[UUID | None] = mapped_column(UUID_TYPE)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str | None] = mapped_column(Text)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    metadata_payload: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB)
    source_address_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    occurred_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class ApplicationEventRow(Base):
    """Append-only externally visible transition evidence, not a queue."""

    __tablename__ = "application_events"
    __table_args__ = (
        UniqueConstraint("event_sequence", name="uq_application_events_sequence"),
        UniqueConstraint(
            "aggregate_type",
            "aggregate_id",
            "aggregate_version",
            name="uq_application_events_aggregate_version",
        ),
        UniqueConstraint(
            "aggregate_type",
            "aggregate_id",
            "event_type",
            "causation_id",
            name="uq_application_events_causation",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("event_schema_version > 0", name="positive_schema_version"),
        CheckConstraint("aggregate_version > 0", name="positive_aggregate_version"),
        CheckConstraint(
            "num_nonnulls(backtest_run_id, paper_session_id) <= 1", name="at_most_one_context"
        ),
        Index("ix_application_events_correlation", "correlation_id"),
        Index("ix_application_events_run_sequence", "backtest_run_id", "event_sequence"),
        Index("ix_application_events_session_sequence", "paper_session_id", "event_sequence"),
        Index("ix_application_events_type_occurred", "event_type", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    event_sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    event_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    aggregate_type: Mapped[str] = mapped_column(Text, nullable=False)
    aggregate_id: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    aggregate_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    configuration_snapshot_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT")
    )
    correlation_id: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    causation_id: Mapped[UUID | None] = mapped_column(UUID_TYPE)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class ReportArtifactRow(Base):
    """Versioned JSON, CSV or static HTML report metadata."""

    __tablename__ = "report_artifacts"
    __table_args__ = (
        UniqueConstraint("report_key", name="uq_report_artifacts_key"),
        UniqueConstraint(
            "backtest_run_id",
            "format",
            "report_schema_version",
            "configuration_snapshot_id",
            name="uq_report_artifacts_logical_identity",
        ),
        CheckConstraint("format IN ('JSON','CSV','STATIC_HTML')", name="valid_format"),
        CheckConstraint("status IN ('GENERATING','AVAILABLE','FAILED')", name="valid_status"),
        CheckConstraint("report_schema_version > 0", name="positive_schema_version"),
        CheckConstraint(
            "content_length_bytes IS NULL OR content_length_bytes >= 0",
            name="nonnegative_content_length",
        ),
        CheckConstraint(
            "content_checksum IS NULL OR octet_length(content_checksum) = 32",
            name="checksum_length",
        ),
        CheckConstraint(
            "status <> 'AVAILABLE' OR (storage_uri IS NOT NULL "
            "AND content_checksum IS NOT NULL AND content_length_bytes IS NOT NULL "
            "AND completed_at IS NOT NULL)",
            name="available_shape",
        ),
        CheckConstraint("status <> 'FAILED' OR failure_code IS NOT NULL", name="failed_has_code"),
        Index("ix_report_artifacts_run_status", "backtest_run_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    report_key: Mapped[str] = mapped_column(Text, nullable=False)
    backtest_run_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT"), nullable=False
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    generation_job_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("jobs.id", ondelete="RESTRICT")
    )
    format: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    storage_uri: Mapped[str | None] = mapped_column(Text)
    content_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    content_length_bytes: Mapped[int | None] = mapped_column(BigInteger)
    report_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    metrics_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    failure_code: Mapped[str | None] = mapped_column(Text)
    failure_summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
