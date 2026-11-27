"""Transactional PostgreSQL fixtures for Phase 3 schema tests."""

import json
import os
from collections.abc import Iterator
from uuid import UUID

import pytest
from sqlalchemy import Connection, create_engine, text

from app.config.models import EffectiveConfiguration

STRATEGY_ID = UUID("00000000-0000-5000-8000-000000000100")
INSTRUMENT_ID = UUID("00000000-0000-5000-8000-000000000001")
CONFIGURATION_ID = UUID("10000000-0000-4000-8000-000000000001")
PORTFOLIO_ID = UUID("20000000-0000-4000-8000-000000000001")
DATASET_ID = UUID("30000000-0000-4000-8000-000000000001")
RUN_ID = UUID("40000000-0000-4000-8000-000000000001")
CANDLE_ID = UUID("50000000-0000-4000-8000-000000000001")
RULE_ID = UUID("60000000-0000-4000-8000-000000000001")


@pytest.fixture
def db_connection() -> Iterator[Connection]:
    """Provide an isolated transaction against the migrated PostgreSQL database."""
    database_url = os.environ["DATABASE_URL"]
    engine = create_engine(database_url, pool_pre_ping=True)
    with engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        try:
            yield connection
        finally:
            if transaction.is_active:
                transaction.rollback()
    engine.dispose()


def insert_configuration(connection: Connection) -> None:
    """Insert one immutable configuration linked to the seeded strategy."""
    canonical_configuration = EffectiveConfiguration.model_validate(
        {
            "mode": "backtest",
            "data": {"instruments": ["BTC/USDT"]},
            "instrument_rule_versions": [
                {"instrument": "BTC/USDT", "version_id": str(RULE_ID)}
            ],
            "historical_dataset_id": str(DATASET_ID),
        }
    ).model_dump(mode="json")
    connection.execute(
        text(
            """
            INSERT INTO configuration_snapshots
                (id, strategy_definition_id, canonical_configuration,
                 configuration_checksum, schema_version, created_by_actor, created_at)
            VALUES
                (:id, :strategy_id, CAST(:configuration AS jsonb), decode(repeat('11', 32), 'hex'),
                 1, 'integration-test', '2024-01-01 00:00:00+00')
            """
        ),
        {
            "id": CONFIGURATION_ID,
            "strategy_id": STRATEGY_ID,
            "configuration": json.dumps(canonical_configuration),
        },
    )


def insert_backtest_context(connection: Connection, *, dataset_status: str = "SEALED") -> None:
    """Insert the minimum immutable graph needed for a backtest context."""
    insert_configuration(connection)
    connection.execute(
        text(
            """
            INSERT INTO paper_portfolios
                (id, portfolio_key, portfolio_kind, quote_asset, status,
                 kill_switch_active, created_at, updated_at, closed_at)
            VALUES
                (:id, 'test-backtest-portfolio', 'BACKTEST', 'USDT', 'CREATED',
                 false, '2024-01-01 00:00:00+00', '2024-01-01 00:00:00+00', NULL)
            """
        ),
        {"id": PORTFOLIO_ID},
    )
    sealed = dataset_status == "SEALED"
    connection.execute(
        text(
            """
            INSERT INTO historical_datasets
                (id, dataset_key, source, interval_code, requested_start, requested_end,
                 status, dataset_checksum, candle_count, created_at, sealed_at,
                 failure_summary)
            VALUES
                (:id, 'test-dataset', 'BINANCE', '15m', '2024-01-01 00:00:00+00',
                 '2024-01-02 00:00:00+00', :status,
                 CASE WHEN :sealed THEN decode(repeat('22', 32), 'hex') ELSE NULL END,
                 0, '2024-01-01 00:00:00+00',
                 CASE WHEN :sealed THEN '2024-01-02 00:00:00+00'::timestamptz ELSE NULL END,
                 NULL)
            """
        ),
        {"id": DATASET_ID, "status": dataset_status, "sealed": sealed},
    )
    connection.execute(
        text(
            """
            INSERT INTO backtest_runs
                (id, run_key, configuration_snapshot_id, strategy_definition_id,
                 historical_dataset_id, portfolio_id, status, started_at, completed_at,
                 failure_code, failure_summary, result_checksum, created_at, updated_at)
            VALUES
                (:id, 'test-run', :configuration_id, :strategy_id, :dataset_id,
                 :portfolio_id, 'CREATED', NULL, NULL, NULL, NULL, NULL,
                 '2024-01-01 00:00:00+00', '2024-01-01 00:00:00+00')
            """
        ),
        {
            "id": RUN_ID,
            "configuration_id": CONFIGURATION_ID,
            "strategy_id": STRATEGY_ID,
            "dataset_id": DATASET_ID,
            "portfolio_id": PORTFOLIO_ID,
        },
    )


def insert_candle(connection: Connection, *, candle_id: UUID = CANDLE_ID) -> None:
    """Insert one valid canonical completed candle."""
    connection.execute(
        text(
            """
            INSERT INTO candles
                (id, source, instrument_id, source_symbol, source_identifier,
                 interval_code, open_time, close_time, open, high, low, close, volume,
                 source_trade_count, is_closed, validation_status, ingested_at,
                 canonical_checksum, raw_payload_checksum)
            VALUES
                (:id, 'BINANCE', :instrument_id, 'BTCUSDT', 'BTCUSDT:15m:1704067200',
                 '15m', '2024-01-01 00:00:00+00', '2024-01-01 00:15:00+00',
                 100, 102, 99, 101, 10, 20, true, 'VALID',
                 '2024-01-01 00:16:00+00', decode(repeat('33', 32), 'hex'),
                 decode(repeat('44', 32), 'hex'))
            """
        ),
        {"id": candle_id, "instrument_id": INSTRUMENT_ID},
    )


def insert_instrument_rule(connection: Connection) -> None:
    """Insert one immutable Binance filter version for risk-decision references."""
    connection.execute(
        text(
            """
            INSERT INTO instrument_rule_versions
                (id, instrument_id, source, source_symbol, price_tick, quantity_step,
                 minimum_quantity, minimum_notional, maximum_quantity, maximum_notional,
                 effective_from, effective_to, observed_at, source_payload, source_checksum)
            VALUES
                (:id, :instrument_id, 'BINANCE', 'BTCUSDT', 0.01, 0.00001,
                 0.00001, 5, NULL, NULL, '2024-01-01 00:00:00+00', NULL,
                 '2024-01-01 00:00:00+00', '{}'::jsonb,
                 decode(repeat('55', 32), 'hex'))
            """
        ),
        {"id": RULE_ID, "instrument_id": INSTRUMENT_ID},
    )
