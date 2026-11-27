"""add cross row invariant guards

Revision ID: 794e3a0f8f9d
Revises: 96ff90f39086
Create Date: 2026-08-14 14:05:17.711637
"""

from collections.abc import Sequence

from alembic import op

revision: str = "794e3a0f8f9d"
down_revision: str | Sequence[str] | None = "96ff90f39086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply the schema changes."""
    op.execute(
        """
        CREATE FUNCTION public.protect_fact_columns()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF (to_jsonb(NEW) - TG_ARGV) IS DISTINCT FROM (to_jsonb(OLD) - TG_ARGV) THEN
                RAISE EXCEPTION '% fact columns are immutable', TG_TABLE_NAME
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    mutable_columns_by_table = {
        "instruments": ("active", "retired_at"),
        "strategy_definitions": ("active", "retired_at"),
        "historical_datasets": (
            "status",
            "dataset_checksum",
            "candle_count",
            "sealed_at",
            "failure_summary",
        ),
        "paper_candle_ingestions": ("processing_status",),
        "paper_portfolios": (
            "status",
            "kill_switch_active",
            "last_kill_switch_event_id",
            "updated_at",
            "closed_at",
        ),
        "backtest_runs": (
            "status",
            "started_at",
            "completed_at",
            "failure_code",
            "failure_summary",
            "result_checksum",
            "updated_at",
        ),
        "paper_sessions": (
            "status",
            "start_audit_event_id",
            "poll_after",
            "started_at",
            "stopped_at",
            "failure_code",
            "failure_summary",
            "updated_at",
        ),
        "jobs": (
            "status",
            "available_at",
            "claimed_by",
            "lease_token",
            "claimed_at",
            "heartbeat_at",
            "lease_expires_at",
            "attempts",
            "cancel_requested_at",
            "error_code",
            "error_summary",
            "result_type",
            "result_id",
            "started_at",
            "completed_at",
            "updated_at",
        ),
        "job_attempts": (
            "outcome",
            "last_heartbeat_at",
            "finished_at",
            "error_code",
            "error_summary",
            "error_details",
            "checkpoint_reference",
        ),
        "trade_intents": (
            "current_status",
            "superseded_by_intent_id",
            "status_updated_at",
        ),
        "orders": (
            "final_risk_decision_id",
            "final_quantity",
            "status",
            "failure_code",
            "failure_summary",
            "status_updated_at",
        ),
        "positions": (
            "exit_fill_id",
            "quantity",
            "holding_candle_count",
            "last_counted_candle_open_time",
            "status",
            "closed_at",
            "realised_pnl",
            "unrealised_pnl",
            "last_valuation_at",
            "updated_at",
        ),
        "reconciliation_runs": (
            "status",
            "expected_checksum",
            "observed_checksum",
            "started_at",
            "completed_at",
            "failure_code",
            "failure_summary",
            "updated_at",
        ),
        "reconciliation_discrepancies": (
            "status",
            "resolution_code",
            "resolution_summary",
            "resolution_audit_event_id",
            "resolved_at",
        ),
        "report_artifacts": (
            "status",
            "storage_uri",
            "content_checksum",
            "content_length_bytes",
            "metrics_summary",
            "failure_code",
            "failure_summary",
            "completed_at",
        ),
    }
    for table_name, mutable_columns in mutable_columns_by_table.items():
        arguments = ", ".join(f"'{column}'" for column in mutable_columns)
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_protect_facts
            BEFORE UPDATE ON public.{table_name}
            FOR EACH ROW EXECUTE FUNCTION public.protect_fact_columns({arguments})
            """
        )

    op.execute(
        """
        CREATE FUNCTION public.validate_context_ownership()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            configured_strategy uuid;
            portfolio_kind text;
            dataset_status text;
        BEGIN
            SELECT strategy_definition_id INTO STRICT configured_strategy
              FROM public.configuration_snapshots
             WHERE id = NEW.configuration_snapshot_id;
            SELECT p.portfolio_kind INTO STRICT portfolio_kind
              FROM public.paper_portfolios p WHERE p.id = NEW.portfolio_id;

            IF configured_strategy <> NEW.strategy_definition_id THEN
                RAISE EXCEPTION 'context strategy does not match configuration snapshot'
                    USING ERRCODE = '23514';
            END IF;
            IF TG_TABLE_NAME = 'backtest_runs' THEN
                SELECT status INTO STRICT dataset_status FROM public.historical_datasets
                 WHERE id = NEW.historical_dataset_id;
                IF portfolio_kind <> 'BACKTEST' OR dataset_status <> 'SEALED' THEN
                    RAISE EXCEPTION 'backtest requires a BACKTEST portfolio and SEALED dataset'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF portfolio_kind <> 'PAPER' THEN
                RAISE EXCEPTION 'paper session requires a PAPER portfolio'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_backtest_runs_context
        AFTER INSERT OR UPDATE ON public.backtest_runs
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_context_ownership();

        CREATE CONSTRAINT TRIGGER trg_paper_sessions_context
        AFTER INSERT OR UPDATE ON public.paper_sessions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_context_ownership();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_evaluation_boundary()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            candle_row public.candles%ROWTYPE;
            indicator_row public.indicator_snapshots%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT candle_row FROM public.candles
             WHERE id = NEW.source_candle_id;
            IF candle_row.instrument_id <> NEW.instrument_id
               OR candle_row.close_time <> NEW.signal_candle_close_time THEN
                RAISE EXCEPTION 'evaluation does not match its completed candle boundary'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.indicator_snapshot_id IS NOT NULL THEN
                SELECT * INTO STRICT indicator_row FROM public.indicator_snapshots
                 WHERE id = NEW.indicator_snapshot_id;
                IF indicator_row.source_candle_id <> NEW.source_candle_id
                   OR indicator_row.instrument_id <> NEW.instrument_id
                   OR indicator_row.configuration_snapshot_id <>
                      NEW.configuration_snapshot_id
                   OR indicator_row.strategy_definition_id <> NEW.strategy_definition_id
                   OR indicator_row.backtest_run_id IS DISTINCT FROM NEW.backtest_run_id
                   OR indicator_row.paper_session_id IS DISTINCT FROM NEW.paper_session_id THEN
                    RAISE EXCEPTION 'evaluation and indicator identities do not match'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_strategy_evaluations_boundary
        AFTER INSERT ON public.strategy_evaluations
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_evaluation_boundary();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_paper_ingestion_instrument()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.candles
                 WHERE id = NEW.candle_id AND instrument_id = NEW.instrument_id
            ) THEN
                RAISE EXCEPTION 'paper ingestion instrument does not match candle'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_paper_candle_ingestions_instrument
        AFTER INSERT OR UPDATE ON public.paper_candle_ingestions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_paper_ingestion_instrument();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_position_fills()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            entry_fill public.fills%ROWTYPE;
            exit_fill public.fills%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT entry_fill FROM public.fills WHERE id = NEW.entry_fill_id;
            IF entry_fill.side <> 'BUY'
               OR entry_fill.portfolio_id <> NEW.portfolio_id
               OR entry_fill.instrument_id <> NEW.instrument_id
               OR entry_fill.quantity <> NEW.opened_quantity
               OR entry_fill.fill_price <> NEW.average_entry_price THEN
                RAISE EXCEPTION 'position does not match entry fill'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.exit_fill_id IS NOT NULL THEN
                SELECT * INTO STRICT exit_fill FROM public.fills WHERE id = NEW.exit_fill_id;
                IF exit_fill.side <> 'SELL'
                   OR exit_fill.portfolio_id <> NEW.portfolio_id
                   OR exit_fill.instrument_id <> NEW.instrument_id
                   OR exit_fill.quantity <> NEW.opened_quantity THEN
                    RAISE EXCEPTION 'position does not match exit fill'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_positions_fills
        AFTER INSERT OR UPDATE ON public.positions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_position_fills();

        CREATE FUNCTION public.validate_holding_progress()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF NEW.holding_candle_count < OLD.holding_candle_count
               OR NEW.holding_candle_count > OLD.holding_candle_count + 1 THEN
                RAISE EXCEPTION 'holding candle count must advance monotonically by one'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.holding_candle_count = OLD.holding_candle_count + 1
               AND (NEW.last_counted_candle_open_time IS NULL
                    OR NEW.last_counted_candle_open_time IS NOT DISTINCT FROM
                       OLD.last_counted_candle_open_time
                    OR (OLD.last_counted_candle_open_time IS NOT NULL
                        AND NEW.last_counted_candle_open_time <=
                            OLD.last_counted_candle_open_time)) THEN
                RAISE EXCEPTION 'holding increment requires a new later candle marker'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.holding_candle_count = OLD.holding_candle_count
               AND NEW.last_counted_candle_open_time IS DISTINCT FROM
                   OLD.last_counted_candle_open_time THEN
                RAISE EXCEPTION 'holding marker cannot change without a count increment'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_positions_holding_progress
        BEFORE UPDATE ON public.positions
        FOR EACH ROW EXECUTE FUNCTION public.validate_holding_progress();
        """
    )


def downgrade() -> None:
    """Revert the schema changes."""
    op.execute("DROP TRIGGER trg_positions_holding_progress ON public.positions")
    op.execute("DROP FUNCTION public.validate_holding_progress()")
    op.execute("DROP TRIGGER trg_positions_fills ON public.positions")
    op.execute("DROP FUNCTION public.validate_position_fills()")
    op.execute(
        "DROP TRIGGER trg_paper_candle_ingestions_instrument ON public.paper_candle_ingestions"
    )
    op.execute("DROP FUNCTION public.validate_paper_ingestion_instrument()")
    op.execute("DROP TRIGGER trg_strategy_evaluations_boundary ON public.strategy_evaluations")
    op.execute("DROP FUNCTION public.validate_evaluation_boundary()")
    op.execute("DROP TRIGGER trg_paper_sessions_context ON public.paper_sessions")
    op.execute("DROP TRIGGER trg_backtest_runs_context ON public.backtest_runs")
    op.execute("DROP FUNCTION public.validate_context_ownership()")

    protected_tables = (
        "instruments",
        "strategy_definitions",
        "historical_datasets",
        "paper_candle_ingestions",
        "paper_portfolios",
        "backtest_runs",
        "paper_sessions",
        "jobs",
        "job_attempts",
        "trade_intents",
        "orders",
        "positions",
        "reconciliation_runs",
        "reconciliation_discrepancies",
        "report_artifacts",
    )
    for table_name in protected_tables:
        op.execute(f"DROP TRIGGER trg_{table_name}_protect_facts ON public.{table_name}")
    op.execute("DROP FUNCTION public.protect_fact_columns()")
