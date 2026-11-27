"""Backtest, paper-session, checkpoint and PostgreSQL job mappings."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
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


class PaperPortfolioRow(Base):
    """Identity and reconstructible current state for a simulated portfolio."""

    __tablename__ = "paper_portfolios"
    __table_args__ = (
        UniqueConstraint("portfolio_key", name="uq_paper_portfolios_key"),
        CheckConstraint("portfolio_kind IN ('BACKTEST','PAPER')", name="valid_kind"),
        CheckConstraint("quote_asset = 'USDT'", name="quote_asset_usdt"),
        CheckConstraint("status IN ('CREATED','ACTIVE','CLOSED','FAILED')", name="valid_status"),
        CheckConstraint("(status = 'CLOSED') = (closed_at IS NOT NULL)", name="closed_shape"),
        Index("ix_paper_portfolios_status_kind", "status", "portfolio_kind"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    portfolio_key: Mapped[str] = mapped_column(Text, nullable=False)
    portfolio_kind: Mapped[str] = mapped_column(Text, nullable=False)
    quote_asset: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    kill_switch_active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    last_kill_switch_event_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "kill_switch_events.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_portfolio_last_kill_event",
        ),
    )
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class BacktestRunRow(Base):
    """One reproducible historical replay."""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        UniqueConstraint("run_key", name="uq_backtest_runs_key"),
        UniqueConstraint("portfolio_id", name="uq_backtest_runs_portfolio"),
        CheckConstraint(
            "status IN ('CREATED','QUEUED','RUNNING','COMPLETED','FAILED','CANCELLED')",
            name="valid_status",
        ),
        CheckConstraint(
            "(status = 'COMPLETED') = (completed_at IS NOT NULL AND result_checksum IS NOT NULL)",
            name="completed_shape",
        ),
        CheckConstraint("status <> 'FAILED' OR failure_code IS NOT NULL", name="failed_has_code"),
        CheckConstraint(
            "result_checksum IS NULL OR octet_length(result_checksum) = 32", name="checksum_length"
        ),
        Index("ix_backtest_runs_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    run_key: Mapped[str] = mapped_column(Text, nullable=False)
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_definition_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    historical_dataset_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("historical_datasets.id", ondelete="RESTRICT"), nullable=False
    )
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    failure_code: Mapped[str | None] = mapped_column(Text)
    failure_summary: Mapped[str | None] = mapped_column(Text)
    result_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class PaperSessionRow(Base):
    """Explicitly managed paper-trading session."""

    __tablename__ = "paper_sessions"
    __table_args__ = (
        UniqueConstraint("session_key", name="uq_paper_sessions_key"),
        CheckConstraint(
            "status IN ('CREATED','START_REQUESTED','RUNNING','PAUSE_REQUESTED',"
            "'PAUSED','STOP_REQUESTED','STOPPED','FAILED')",
            name="valid_status",
        ),
        CheckConstraint(
            "status <> 'RUNNING' OR (start_audit_event_id IS NOT NULL AND started_at IS NOT NULL)",
            name="running_has_start_evidence",
        ),
        CheckConstraint("status <> 'FAILED' OR failure_code IS NOT NULL", name="failed_has_code"),
        Index(
            "uq_paper_sessions_active_portfolio",
            "portfolio_id",
            unique=True,
            postgresql_where=text(
                "status IN ('START_REQUESTED','RUNNING','PAUSE_REQUESTED','STOP_REQUESTED')"
            ),
        ),
        Index("ix_paper_sessions_status_poll", "status", "poll_after"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    session_key: Mapped[str] = mapped_column(Text, nullable=False)
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_definition_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("strategy_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    start_audit_event_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "audit_events.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_paper_session_start_audit",
        ),
    )
    poll_after: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    stopped_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    failure_code: Mapped[str | None] = mapped_column(Text)
    failure_summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class ProcessingCheckpointRow(Base):
    """Crash-safe close/open progress for one context and instrument."""

    __tablename__ = "processing_checkpoints"
    __table_args__ = (
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint("current_phase IN ('CLOSE','OPEN')", name="valid_phase"),
        CheckConstraint(
            "close_processing_status IN ('PENDING','COMPLETED')", name="valid_close_status"
        ),
        CheckConstraint(
            "open_processing_status IN ('PENDING','COMPLETED')", name="valid_open_status"
        ),
        CheckConstraint("lock_version >= 0", name="nonnegative_lock_version"),
        CheckConstraint("octet_length(state_checksum) = 32", name="state_checksum_length"),
        CheckConstraint(
            "close_payload_checksum IS NULL OR octet_length(close_payload_checksum) = 32",
            name="close_checksum_length",
        ),
        CheckConstraint(
            "open_payload_checksum IS NULL OR octet_length(open_payload_checksum) = 32",
            name="open_checksum_length",
        ),
        Index(
            "uq_processing_checkpoints_run_instrument",
            "backtest_run_id",
            "instrument_id",
            unique=True,
            postgresql_where=text("backtest_run_id IS NOT NULL"),
        ),
        Index(
            "uq_processing_checkpoints_session_instrument",
            "paper_session_id",
            "instrument_id",
            unique=True,
            postgresql_where=text("paper_session_id IS NOT NULL"),
        ),
        Index("ix_processing_checkpoints_run_next", "backtest_run_id", "next_expected_open_time"),
        Index(
            "ix_processing_checkpoints_session_next", "paper_session_id", "next_expected_open_time"
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    last_completed_candle_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT")
    )
    last_completed_boundary: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    next_expected_open_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    current_phase: Mapped[str] = mapped_column(Text, nullable=False)
    close_event_identity: Mapped[str | None] = mapped_column(Text)
    close_payload_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    close_processing_status: Mapped[str] = mapped_column(Text, nullable=False)
    open_event_identity: Mapped[str | None] = mapped_column(Text)
    open_payload_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    open_processing_status: Mapped[str] = mapped_column(Text, nullable=False)
    last_close_event_guard_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "processing_event_guards.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_checkpoint_last_close_guard",
        ),
    )
    last_open_event_guard_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "processing_event_guards.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_checkpoint_last_open_guard",
        ),
    )
    state_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    lock_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class JobRow(Base):
    """Mutable PostgreSQL-backed work item."""

    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("job_type", "unique_job_key", name="uq_jobs_type_key"),
        CheckConstraint(
            "job_type IN ('IMPORT_MARKET_DATA','RUN_BACKTEST','GENERATE_REPORT',"
            "'RECONCILE_PORTFOLIO','ORCHESTRATE_PAPER_SESSION')",
            name="valid_type",
        ),
        CheckConstraint(
            "status IN ('QUEUED','CLAIMED','RUNNING','RETRY_WAIT','COMPLETED',"
            "'FAILED','CANCEL_REQUESTED','CANCELLED')",
            name="valid_status",
        ),
        CheckConstraint("payload_schema_version > 0", name="positive_schema_version"),
        CheckConstraint(
            "max_attempts > 0 AND attempts >= 0 AND attempts <= max_attempts", name="valid_attempts"
        ),
        CheckConstraint(
            "(status IN ('CLAIMED','RUNNING')) = (claimed_by IS NOT NULL "
            "AND lease_token IS NOT NULL AND claimed_at IS NOT NULL "
            "AND heartbeat_at IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="lease_shape",
        ),
        CheckConstraint(
            "status NOT IN ('COMPLETED','FAILED','CANCELLED') OR completed_at IS NOT NULL",
            name="terminal_has_completion",
        ),
        CheckConstraint("status <> 'FAILED' OR error_code IS NOT NULL", name="failed_has_code"),
        CheckConstraint("(result_type IS NULL) = (result_id IS NULL)", name="result_shape"),
        Index(
            "ix_jobs_claim",
            text("priority DESC"),
            "available_at",
            "created_at",
            postgresql_where=text("status IN ('QUEUED','RETRY_WAIT')"),
        ),
        Index("ix_jobs_status_lease", "status", "lease_expires_at"),
        Index("ix_jobs_result", "result_id"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    job_type: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    unique_job_key: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    available_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    claimed_by: Mapped[str | None] = mapped_column(Text)
    lease_token: Mapped[UUID | None] = mapped_column(UUID_TYPE)
    claimed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    heartbeat_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    lease_expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    error_code: Mapped[str | None] = mapped_column(Text)
    error_summary: Mapped[str | None] = mapped_column(Text)
    result_type: Mapped[str | None] = mapped_column(Text)
    result_id: Mapped[UUID | None] = mapped_column(UUID_TYPE)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class JobAttemptRow(Base):
    """Append-oriented evidence for one job lease attempt."""

    __tablename__ = "job_attempts"
    __table_args__ = (
        UniqueConstraint("job_id", "attempt_number", name="uq_job_attempts_number"),
        UniqueConstraint("lease_token", name="uq_job_attempts_lease_token"),
        CheckConstraint("attempt_number > 0", name="positive_attempt"),
        CheckConstraint(
            "outcome IN ('CLAIMED','COMPLETED','RETRYABLE_FAILURE',"
            "'TERMINAL_FAILURE','CANCELLED','ABANDONED')",
            name="valid_outcome",
        ),
        CheckConstraint(
            "outcome = 'CLAIMED' OR finished_at IS NOT NULL", name="terminal_has_finish"
        ),
        Index("ix_job_attempts_job_started", "job_id", "started_at"),
        Index(
            "ix_job_attempts_unfinished",
            "job_id",
            "started_at",
            postgresql_where=text("finished_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("jobs.id", ondelete="RESTRICT"), nullable=False
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_token: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    worker_id: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    last_heartbeat_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    error_code: Mapped[str | None] = mapped_column(Text)
    error_summary: Mapped[str | None] = mapped_column(Text)
    error_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    checkpoint_reference: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
