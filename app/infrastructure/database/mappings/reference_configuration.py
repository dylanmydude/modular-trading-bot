"""Reference and immutable configuration persistence mappings."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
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
from app.infrastructure.database.types import (
    TIMESTAMPTZ,
    TRADING_NUMERIC,
    UUID_TYPE,
)


class InstrumentRow(Base):
    """Exchange-neutral instrument reference."""

    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("canonical_symbol", name="uq_instruments_canonical_symbol"),
        UniqueConstraint(
            "base_asset",
            "quote_asset",
            "market_type",
            name="uq_instruments_asset_market",
        ),
        CheckConstraint("base_asset <> quote_asset", name="base_quote_differ"),
        CheckConstraint("market_type = 'SPOT'", name="market_type_spot"),
        CheckConstraint(
            "canonical_symbol IN ('BTC/USDT', 'ETH/USDT')",
            name="version_one_symbol",
        ),
        Index("ix_instruments_active_symbol", "active", "canonical_symbol"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    canonical_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    base_asset: Mapped[str] = mapped_column(Text, nullable=False)
    quote_asset: Mapped[str] = mapped_column(Text, nullable=False)
    market_type: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class InstrumentRuleVersionRow(Base):
    """Immutable version of public simulator filters."""

    __tablename__ = "instrument_rule_versions"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "source",
            "effective_from",
            name="uq_instrument_rules_effective_from",
        ),
        UniqueConstraint(
            "instrument_id",
            "source",
            "source_checksum",
            name="uq_instrument_rules_source_checksum",
        ),
        CheckConstraint("source = 'BINANCE'", name="source_binance"),
        CheckConstraint("price_tick > 0", name="positive_price_tick"),
        CheckConstraint("quantity_step > 0", name="positive_quantity_step"),
        CheckConstraint("minimum_quantity >= 0", name="nonnegative_minimum_quantity"),
        CheckConstraint("minimum_notional >= 0", name="nonnegative_minimum_notional"),
        CheckConstraint(
            "maximum_quantity IS NULL OR maximum_quantity > 0",
            name="positive_maximum_quantity",
        ),
        CheckConstraint(
            "maximum_notional IS NULL OR maximum_notional > 0",
            name="positive_maximum_notional",
        ),
        CheckConstraint(
            "effective_to IS NULL OR effective_to > effective_from",
            name="valid_effective_range",
        ),
        CheckConstraint("octet_length(source_checksum) = 32", name="checksum_length"),
        Index(
            "uq_instrument_rules_current",
            "instrument_id",
            "source",
            unique=True,
            postgresql_where=text("effective_to IS NULL"),
        ),
        Index(
            "ix_instrument_rules_source_symbol_effective",
            "source",
            "source_symbol",
            text("effective_from DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    instrument_id: Mapped[UUID] = mapped_column(
        UUID_TYPE,
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    price_tick: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    quantity_step: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    minimum_quantity: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    minimum_notional: Mapped[Decimal] = mapped_column(TRADING_NUMERIC, nullable=False)
    maximum_quantity: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    maximum_notional: Mapped[Decimal | None] = mapped_column(TRADING_NUMERIC)
    effective_from: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    effective_to: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    observed_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    source_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class StrategyDefinitionRow(Base):
    """Immutable strategy behavioural-version identity."""

    __tablename__ = "strategy_definitions"
    __table_args__ = (
        UniqueConstraint(
            "strategy_name",
            "strategy_version",
            name="uq_strategy_definitions_name_version",
        ),
        UniqueConstraint(
            "ruleset_document_checksum",
            name="uq_strategy_definitions_ruleset_checksum",
        ),
        CheckConstraint(
            "octet_length(ruleset_document_checksum) = 32",
            name="ruleset_checksum_length",
        ),
        Index("ix_strategy_definitions_active_name", "active", "strategy_name"),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    strategy_name: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_version: Mapped[str] = mapped_column(Text, nullable=False)
    implementation_class: Mapped[str] = mapped_column(Text, nullable=False)
    ruleset_document_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class ConfigurationSnapshotRow(Base):
    """Content-addressed immutable effective configuration."""

    __tablename__ = "configuration_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "configuration_checksum",
            name="uq_configuration_snapshots_checksum",
        ),
        CheckConstraint(
            "octet_length(configuration_checksum) = 32",
            name="checksum_length",
        ),
        CheckConstraint("schema_version > 0", name="positive_schema_version"),
        Index(
            "ix_configuration_snapshots_strategy_created",
            "strategy_definition_id",
            text("created_at DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(UUID_TYPE, primary_key=True)
    strategy_definition_id: Mapped[UUID] = mapped_column(
        UUID_TYPE,
        ForeignKey("strategy_definitions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    canonical_configuration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    configuration_checksum: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by_actor: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
