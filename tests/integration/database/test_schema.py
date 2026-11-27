"""Schema-shape, precision, seed and index tests."""

from sqlalchemy import Connection, inspect, text

EXPECTED_TABLES = {
    "application_events",
    "audit_events",
    "backtest_runs",
    "balance_ledger_entries",
    "candle_source_observations",
    "candles",
    "configuration_snapshots",
    "executable_open_observations",
    "fills",
    "historical_dataset_candles",
    "historical_datasets",
    "indicator_snapshots",
    "instrument_rule_versions",
    "instruments",
    "job_attempts",
    "jobs",
    "kill_switch_events",
    "market_data_import_checkpoints",
    "orders",
    "paper_candle_ingestions",
    "paper_portfolios",
    "paper_sessions",
    "portfolio_balances",
    "portfolio_snapshots",
    "positions",
    "processing_checkpoints",
    "processing_event_guards",
    "reconciliation_discrepancies",
    "reconciliation_runs",
    "report_artifacts",
    "risk_decisions",
    "strategy_definitions",
    "strategy_evaluations",
    "trade_intents",
}


def test_complete_schema_and_uuid_primary_keys(db_connection: Connection) -> None:
    inspector = inspect(db_connection)
    assert set(inspector.get_table_names()) >= EXPECTED_TABLES
    for table_name in EXPECTED_TABLES:
        primary_key = inspector.get_pk_constraint(table_name)
        assert primary_key["constrained_columns"] == ["id"]
        id_column = next(
            column for column in inspector.get_columns(table_name) if column["name"] == "id"
        )
        assert str(id_column["type"]) == "UUID"


def test_timestamp_and_decimal_storage_policy(db_connection: Connection) -> None:
    binary_float_count = db_connection.scalar(
        text(
            """
            SELECT count(*) FROM information_schema.columns
             WHERE table_schema = 'public'
               AND table_name = ANY(:tables)
               AND data_type IN ('real', 'double precision')
            """
        ),
        {"tables": list(EXPECTED_TABLES)},
    )
    naive_timestamp_count = db_connection.scalar(
        text(
            """
            SELECT count(*) FROM information_schema.columns
             WHERE table_schema = 'public'
               AND table_name = ANY(:tables)
               AND data_type = 'timestamp without time zone'
            """
        ),
        {"tables": list(EXPECTED_TABLES)},
    )
    numeric_shapes = db_connection.execute(
        text(
            """
            SELECT DISTINCT numeric_precision, numeric_scale
              FROM information_schema.columns
             WHERE table_schema = 'public'
               AND table_name = ANY(:tables)
               AND data_type = 'numeric'
            """
        ),
        {"tables": list(EXPECTED_TABLES)},
    ).all()
    assert binary_float_count == 0
    assert naive_timestamp_count == 0
    assert set(numeric_shapes) == {(38, 18), (20, 12)}


def test_all_foreign_keys_restrict_deletion(db_connection: Connection) -> None:
    delete_rules = db_connection.scalars(
        text(
            """
            SELECT DISTINCT delete_rule
              FROM information_schema.referential_constraints
             WHERE constraint_schema = 'public'
            """
        )
    ).all()
    assert delete_rules == ["RESTRICT"]


def test_version_one_seeds_are_exact_and_unique(db_connection: Connection) -> None:
    instruments = db_connection.execute(
        text(
            """
            SELECT canonical_symbol, base_asset, quote_asset
              FROM instruments ORDER BY canonical_symbol
            """
        )
    ).all()
    strategy = db_connection.execute(
        text(
            """
            SELECT strategy_name, strategy_version, implementation_class,
                   encode(ruleset_document_checksum, 'hex')
              FROM strategy_definitions
             WHERE strategy_name = 'vwap_momentum' AND strategy_version = '1.0.0'
            """
        )
    ).one()
    assert [tuple(row) for row in instruments] == [
        ("BTC/USDT", "BTC", "USDT"),
        ("ETH/USDT", "ETH", "USDT"),
    ]
    assert strategy == (
        "vwap_momentum",
        "1.0.0",
        "VwapMomentumStrategy",
        "cd071ea58b14331ab7f593ea6a95e265d5df7a8101afb238350238efbc68d6a8",
    )


def test_open_observation_is_narrow_and_fill_references_it(db_connection: Connection) -> None:
    inspector = inspect(db_connection)
    open_columns = {
        column["name"] for column in inspector.get_columns("executable_open_observations")
    }
    assert {"high", "low", "close", "volume", "candle"}.isdisjoint(open_columns)
    assert {
        "instrument_id",
        "interval_code",
        "opening_timestamp",
        "executable_reference_open_price",
        "source_identity",
        "observation_timestamp",
    } <= open_columns
    fill_columns = {column["name"]: column for column in inspector.get_columns("fills")}
    assert fill_columns["executable_open_observation_id"]["nullable"] is False
    assert "executable_candle_id" not in fill_columns


def test_job_claim_and_active_position_indexes_exist(db_connection: Connection) -> None:
    index_definitions: dict[str, str] = dict(
        tuple(row)
        for row in db_connection.execute(
            text(
                """
                SELECT indexname, indexdef FROM pg_indexes
                 WHERE schemaname = 'public'
                   AND indexname IN (
                       'ix_jobs_claim',
                       'uq_positions_active_portfolio_instrument',
                       'uq_processing_event_guards_run_identity',
                       'uq_processing_event_guards_session_identity'
                   )
                """
            )
        ).all()
    )
    assert set(index_definitions) == {
        "ix_jobs_claim",
        "uq_positions_active_portfolio_instrument",
        "uq_processing_event_guards_run_identity",
        "uq_processing_event_guards_session_identity",
    }
    assert "WHERE (status = ANY" in index_definitions["ix_jobs_claim"]
    assert "UNIQUE INDEX" in index_definitions["uq_positions_active_portfolio_instrument"]
