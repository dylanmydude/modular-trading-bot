"""Append-only accounting and fill-derived portfolio projection mappings."""

from datetime import datetime
from decimal import Decimal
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
from app.infrastructure.database.types import (
    RATE_NUMERIC,
    TIMESTAMPTZ,
    TRADING_NUMERIC,
    UUID_TYPE,
)


class BalanceLedgerEntryRow(Base):
    """Authoritative append-only simulated balance movement."""

    __tablename__ = "balance_ledger_entries"
    __table_args__ = (
        UniqueConstraint("ledger_sequence", name="uq_balance_ledger_entries_sequence"),
        UniqueConstraint("idempotency_key", name="uq_balance_ledger_entries_idempotency_key"),
        UniqueConstraint(
            "fill_id",
            "entry_type",
            "asset_code",
            "bucket",
            name="uq_balance_ledger_entries_fill_movement",
        ),
        CheckConstraint("bucket IN ('AVAILABLE','RESERVED','REALISED_PNL')", name="valid_bucket"),
        CheckConstraint(
            "entry_type IN ('DEPOSIT','RESERVE','RELEASE','BUY_NOTIONAL',"
            "'BUY_ASSET','SELL_ASSET','SELL_PROCEEDS','FEE','REALISED_PNL',"
            "'ADJUSTMENT')",
            name="valid_entry_type",
        ),
        CheckConstraint("amount <> 0", name="nonzero_amount"),
        CheckConstraint(
            "entry_type <> 'ADJUSTMENT' OR (reconciliation_run_id IS NOT NULL "
            "AND audit_event_id IS NOT NULL)",
            name="adjustment_authority",
        ),
        CheckConstraint(
            "entry_type <> 'DEPOSIT' OR audit_event_id IS NOT NULL", name="deposit_authority"
        ),
        CheckConstraint(
            "entry_type <> 'REALISED_PNL' OR bucket = 'REALISED_PNL'", name="realised_pnl_bucket"
        ),
        Index("ix_balance_ledger_entries_portfolio_sequence", "portfolio_id", "ledger_sequence"),
        Index(
            "ix_balance_ledger_entries_portfolio_asset_bucket_sequence",
            "portfolio_id",
            "asset_code",
            "bucket",
            "ledger_sequence",
        ),
        Index("ix_balance_ledger_entries_fill", "fill_id"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    ledger_sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    ledger_group_id: Mapped[UUID] = mapped_column(UUID_TYPE, nullable=False)
    asset_code: Mapped[str] = mapped_column(Text, nullable=False)
    bucket: Mapped[str] = mapped_column(Text, nullable=False)
    entry_type: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    order_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("orders.id", ondelete="RESTRICT")
    )
    fill_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("fills.id", ondelete="RESTRICT")
    )
    reconciliation_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "reconciliation_runs.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_ledger_reconciliation_run",
        ),
    )
    audit_event_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE,
        ForeignKey(
            "audit_events.id",
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_ledger_audit_event",
        ),
    )
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    effective_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)


class PortfolioBalanceRow(Base):
    """Rebuildable exact-balance cache derived from the ledger."""

    __tablename__ = "portfolio_balances"
    __table_args__ = (
        UniqueConstraint(
            "portfolio_id", "asset_code", name="uq_portfolio_balances_portfolio_asset"
        ),
        CheckConstraint(
            "available_amount >= 0 AND reserved_amount >= 0", name="nonnegative_amounts"
        ),
        CheckConstraint("last_ledger_sequence >= 0", name="nonnegative_ledger_sequence"),
        CheckConstraint("octet_length(projection_checksum) = 32", name="checksum_length"),
        Index("ix_portfolio_balances_portfolio_asset", "portfolio_id", "asset_code"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    asset_code: Mapped[str] = mapped_column(Text, nullable=False)
    available_amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    reserved_amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    last_ledger_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    projection_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class PositionRow(Base):
    """One long simulated position round trip."""

    __tablename__ = "positions"
    __table_args__ = (
        UniqueConstraint("entry_fill_id", name="uq_positions_entry_fill"),
        Index(
            "uq_positions_exit_fill",
            "exit_fill_id",
            unique=True,
            postgresql_where=text("exit_fill_id IS NOT NULL"),
        ),
        Index(
            "uq_positions_active_portfolio_instrument",
            "portfolio_id",
            "instrument_id",
            unique=True,
            postgresql_where=text("status IN ('OPEN','EXIT_PENDING')"),
        ),
        CheckConstraint("opened_quantity > 0 AND quantity >= 0", name="valid_quantities"),
        CheckConstraint("average_entry_price > 0", name="positive_average_entry_price"),
        CheckConstraint(
            "fixed_stop_price >= 0 AND fixed_stop_price < average_entry_price", name="valid_stop"
        ),
        CheckConstraint("fixed_target_price > average_entry_price", name="valid_target"),
        CheckConstraint("initial_monetary_risk > 0", name="positive_initial_risk"),
        CheckConstraint("holding_candle_count BETWEEN 0 AND 16", name="valid_holding_count"),
        CheckConstraint("status IN ('OPEN','EXIT_PENDING','CLOSED')", name="valid_status"),
        CheckConstraint(
            "(status IN ('OPEN','EXIT_PENDING') AND quantity > 0 "
            "AND exit_fill_id IS NULL AND closed_at IS NULL) OR "
            "(status = 'CLOSED' AND quantity = 0 "
            "AND exit_fill_id IS NOT NULL AND closed_at IS NOT NULL)",
            name="status_shape",
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("instruments.id", ondelete="RESTRICT"), nullable=False
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    entry_fill_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("fills.id", ondelete="RESTRICT"), nullable=False
    )
    exit_fill_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("fills.id", ondelete="RESTRICT")
    )
    opened_quantity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    average_entry_price: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    fixed_stop_price: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    fixed_target_price: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    initial_monetary_risk: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    holding_candle_count: Mapped[int] = mapped_column(Integer, nullable=False)
    last_counted_candle_open_time: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    opened_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    realised_pnl: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    unrealised_pnl: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    last_valuation_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class PortfolioSnapshotRow(Base):
    """Immutable point-in-time valuation and performance snapshot."""

    __tablename__ = "portfolio_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "portfolio_id", "as_of", "last_ledger_sequence", name="uq_portfolio_snapshots_boundary"
        ),
        CheckConstraint("num_nonnulls(backtest_run_id, paper_session_id) = 1", name="one_context"),
        CheckConstraint(
            "cash_available >= 0 AND cash_reserved >= 0 AND holdings_value >= 0 AND equity >= 0",
            name="nonnegative_values",
        ),
        CheckConstraint(
            "fees_total >= 0 AND slippage_total >= 0 AND gross_exposure >= 0 "
            "AND drawdown_amount >= 0 AND drawdown_rate >= 0",
            name="nonnegative_metrics",
        ),
        CheckConstraint("last_ledger_sequence >= 0", name="nonnegative_ledger_sequence"),
        CheckConstraint("octet_length(snapshot_checksum) = 32", name="checksum_length"),
        Index(
            "uq_portfolio_snapshots_run_boundary",
            "backtest_run_id",
            "as_of",
            "last_ledger_sequence",
            unique=True,
            postgresql_where=text("backtest_run_id IS NOT NULL"),
        ),
        Index(
            "uq_portfolio_snapshots_session_boundary",
            "paper_session_id",
            "as_of",
            "last_ledger_sequence",
            unique=True,
            postgresql_where=text("paper_session_id IS NOT NULL"),
        ),
        Index("ix_portfolio_snapshots_portfolio_as_of", "portfolio_id", "as_of"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    portfolio_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("paper_portfolios.id", ondelete="RESTRICT"), nullable=False
    )
    backtest_run_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("backtest_runs.id", ondelete="RESTRICT")
    )
    paper_session_id: Mapped[UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("paper_sessions.id", ondelete="RESTRICT")
    )
    configuration_snapshot_id: Mapped[UUID] = mapped_column(
        UUID_TYPE, ForeignKey("configuration_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    as_of: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    cash_available: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    cash_reserved: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    holdings_value: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    equity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    realised_pnl: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    unrealised_pnl: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    fees_total: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    slippage_total: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    gross_exposure: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    drawdown_amount: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    drawdown_rate: Mapped[Decimal] = mapped_column(RATE_NUMERIC, nullable=False)
    valuation_prices: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    last_ledger_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    snapshot_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
