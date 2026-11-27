"""Canonical market-data, source evidence and dataset mappings."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.base import Base
from app.infrastructure.database.types import TIMESTAMPTZ, TRADING_NUMERIC, UUID_TYPE


class CandleRow(Base):
    """Immutable canonical completed 15-minute candle."""

    __tablename__ = "candles"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "instrument_id",
            "interval_code",
            "open_time",
            name="uq_candles_source_instrument_interval_open",
        ),
        UniqueConstraint(
            "source",
            "source_symbol",
            "interval_code",
            "source_identifier",
            name="uq_candles_source_identifier",
        ),
        CheckConstraint("source = 'BINANCE'", name="source_binance"),
        CheckConstraint("interval_code = '15m'", name="interval_15m"),
        CheckConstraint(
            "close_time = open_time + interval '15 minutes'",
            name="exact_interval",
        ),
        CheckConstraint(
            "open >= 0 AND high >= 0 AND low >= 0 AND close >= 0 AND volume >= 0",
            name="nonnegative_ohlcv",
        ),
        CheckConstraint("high >= greatest(open, close, low)", name="valid_high"),
        CheckConstraint("low <= least(open, close, high)", name="valid_low"),
        CheckConstraint("is_closed", name="closed_only"),
        CheckConstraint("validation_status = 'VALID'", name="valid_only"),
        CheckConstraint("octet_length(canonical_checksum) = 32", name="canonical_checksum_length"),
        CheckConstraint("octet_length(raw_payload_checksum) = 32", name="raw_checksum_length"),
        Index("ix_candles_instrument_interval_open", "instrument_id", "interval_code", "open_time"),
        Index("ix_candles_source_symbol_open", "source", "source_symbol", "open_time"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    source_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    source_identifier: Mapped[str] = mapped_column(Text, nullable=False)
    interval_code: Mapped[str] = mapped_column(Text, nullable=False)
    open_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    close_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    open: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    high: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    low: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    close: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    volume: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    source_trade_count: Mapped[int | None] = mapped_column(BigInteger)
    is_closed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    validation_status: Mapped[str] = mapped_column(Text, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    canonical_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    raw_payload_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class CandleSourceObservationRow(Base):
    """Append-only evidence for every material public source payload."""

    __tablename__ = "candle_source_observations"
    __table_args__ = (
        UniqueConstraint("observation_sequence", name="uq_candle_observations_sequence"),
        CheckConstraint("source = 'BINANCE'", name="source_binance"),
        CheckConstraint("interval_code = '15m'", name="interval_15m"),
        CheckConstraint(
            "outcome IN ('ACCEPTED','IDENTICAL_DUPLICATE','INCOMPLETE',"
            "'INVALID','CONFLICT','RATE_LIMIT_METADATA')",
            name="valid_outcome",
        ),
        CheckConstraint("num_nonnulls(job_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint("octet_length(raw_payload_checksum) = 32", name="checksum_length"),
        Index(
            "uq_candle_observations_job_payload",
            "source",
            "raw_payload_checksum",
            "job_id",
            unique=True,
            postgresql_where=text("job_id IS NOT NULL"),
        ),
        Index(
            "uq_candle_observations_session_payload",
            "source",
            "raw_payload_checksum",
            "paper_session_id",
            unique=True,
            postgresql_where=text("paper_session_id IS NOT NULL"),
        ),
        Index(
            "ix_candle_observations_source_symbol_open",
            "source",
            "source_symbol",
            "observed_open_time",
        ),
        Index("ix_candle_observations_outcome_observed", "outcome", "observed_at"),
        Index("ix_candle_observations_candle", "candle_id"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    observation_sequence: Mapped[int] = mapped_column(
        BigInteger, Identity(always=True), nullable=False
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    interval_code: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT")
    )
    observed_open_time: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    candle_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT")
    )
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    raw_payload_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    validation_errors: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    job_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("jobs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    observed_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class HistoricalDatasetRow(Base):
    """Reproducible collection of canonical candles."""

    __tablename__ = "historical_datasets"
    __table_args__ = (
        UniqueConstraint("dataset_key", name="uq_historical_datasets_key"),
        Index(
            "uq_historical_datasets_checksum",
            "dataset_checksum",
            unique=True,
            postgresql_where=text("dataset_checksum IS NOT NULL"),
        ),
        CheckConstraint("source = 'BINANCE'", name="source_binance"),
        CheckConstraint("interval_code = '15m'", name="interval_15m"),
        CheckConstraint("requested_end > requested_start", name="valid_range"),
        CheckConstraint(
            "status IN ('BUILDING','VALIDATING','SEALED','FAILED')", name="valid_status"
        ),
        CheckConstraint("candle_count >= 0", name="nonnegative_count"),
        CheckConstraint(
            "(status = 'SEALED') = (dataset_checksum IS NOT NULL AND sealed_at IS NOT NULL)",
            name="sealed_shape",
        ),
        CheckConstraint(
            "dataset_checksum IS NULL OR octet_length(dataset_checksum) = 32",
            name="checksum_length",
        ),
        Index("ix_historical_datasets_status_created", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    dataset_key: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    interval_code: Mapped[str] = mapped_column(Text, nullable=False)
    requested_start: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    requested_end: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    dataset_checksum: Mapped[bytes | None] = mapped_column(LargeBinary)
    candle_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    sealed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    failure_summary: Mapped[str | None] = mapped_column(Text)


class HistoricalDatasetCandleRow(Base):
    """Immutable membership of a candle in a historical dataset."""

    __tablename__ = "historical_dataset_candles"
    __table_args__ = (
        UniqueConstraint("historical_dataset_id", "candle_id", name="uq_dataset_candles_member"),
        UniqueConstraint(
            "historical_dataset_id", "instrument_id", "ordinal", name="uq_dataset_candles_ordinal"
        ),
        CheckConstraint("ordinal >= 0", name="nonnegative_ordinal"),
        Index("ix_dataset_candles_read", "historical_dataset_id", "instrument_id", "ordinal"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    historical_dataset_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("historical_datasets.id", ondelete="RESTRICT"), nullable=False
    )
    candle_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(BigInteger, nullable=False)
    added_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class MarketDataImportCheckpointRow(Base):
    """Mutable, restartable historical-import projection."""

    __tablename__ = "market_data_import_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "historical_dataset_id", "instrument_id", name="uq_import_checkpoints_context"
        ),
        CheckConstraint(
            "page_count >= 0 AND row_count >= 0 AND lock_version >= 0", name="nonnegative_counters"
        ),
        CheckConstraint(
            "state IN ('PENDING','IMPORTING','COMPLETE','PAUSED','FAILED')", name="valid_state"
        ),
        Index("ix_import_checkpoints_state_updated", "state", "updated_at"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    historical_dataset_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("historical_datasets.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    next_open_time: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    last_persisted_open_time: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    page_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    row_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    last_error_code: Mapped[str | None] = mapped_column(Text)
    lock_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class PaperCandleIngestionRow(Base):
    """Paper-session eligibility evidence for a canonical candle."""

    __tablename__ = "paper_candle_ingestions"
    __table_args__ = (
        UniqueConstraint(
            "paper_session_id", "candle_id", name="uq_paper_candle_ingestions_session_candle"
        ),
        CheckConstraint("freshness_status IN ('FRESH','STALE')", name="valid_freshness"),
        CheckConstraint(
            "continuity_status IN ('CONTINUOUS','GAP','OUT_OF_ORDER','CONFLICT')",
            name="valid_continuity",
        ),
        CheckConstraint(
            "processing_status IN ('RECEIVED','ELIGIBLE','PROCESSED','BLOCKED','DUPLICATE')",
            name="valid_processing_status",
        ),
        Index(
            "ix_paper_candle_ingestions_session_instrument_received",
            "paper_session_id",
            "instrument_id",
            "received_at",
        ),
        Index(
            "ix_paper_candle_ingestions_pending",
            "paper_session_id",
            "instrument_id",
            "received_at",
            postgresql_where=text("processing_status IN ('RECEIVED','ELIGIBLE')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    paper_session_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT"), nullable=False
    )
    candle_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("candles.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    confirmed_closed_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    freshness_deadline: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    freshness_status: Mapped[str] = mapped_column(Text, nullable=False)
    continuity_status: Mapped[str] = mapped_column(Text, nullable=False)
    processing_status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
