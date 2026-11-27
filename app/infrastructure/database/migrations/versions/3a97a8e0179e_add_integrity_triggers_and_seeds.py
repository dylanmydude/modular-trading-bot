"""add integrity triggers and seeds

Revision ID: 3a97a8e0179e
Revises: e9bfc7a8b3f5
Create Date: 2026-08-14 13:49:08.719375
"""

# ruff: noqa: E501

from collections.abc import Sequence

from alembic import op

revision: str = "3a97a8e0179e"
down_revision: str | Sequence[str] | None = "e9bfc7a8b3f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply the schema changes."""
    op.create_unique_constraint(
        "uq_kill_switch_events_cycle_type",
        "kill_switch_events",
        ["portfolio_id", "activation_cycle_id", "event_type"],
    )

    op.execute(
        """
        CREATE FUNCTION public.prevent_row_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            RAISE EXCEPTION '% rows are immutable and append-only', TG_TABLE_NAME
                USING ERRCODE = '55000';
        END;
        $$
        """
    )

    immutable_tables = (
        "instrument_rule_versions",
        "configuration_snapshots",
        "candles",
        "candle_source_observations",
        "indicator_snapshots",
        "strategy_evaluations",
        "risk_decisions",
        "executable_open_observations",
        "fills",
        "balance_ledger_entries",
        "portfolio_snapshots",
        "kill_switch_events",
        "audit_events",
        "application_events",
    )
    for table_name in immutable_tables:
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_immutable
            BEFORE UPDATE OR DELETE ON public.{table_name}
            FOR EACH ROW EXECUTE FUNCTION public.prevent_row_mutation()
            """
        )

    op.execute(
        """
        CREATE FUNCTION public.protect_sealed_dataset()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF OLD.status = 'SEALED' AND NEW IS DISTINCT FROM OLD THEN
                RAISE EXCEPTION 'sealed historical dataset % is immutable', OLD.id
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_historical_datasets_sealed
        BEFORE UPDATE ON public.historical_datasets
        FOR EACH ROW EXECUTE FUNCTION public.protect_sealed_dataset();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_dataset_membership()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            dataset_row public.historical_datasets%ROWTYPE;
            candle_row public.candles%ROWTYPE;
            target_dataset_id uuid;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                RAISE EXCEPTION 'historical dataset membership cannot be updated'
                    USING ERRCODE = '55000';
            END IF;

            target_dataset_id := CASE WHEN TG_OP = 'DELETE'
                THEN OLD.historical_dataset_id ELSE NEW.historical_dataset_id END;
            SELECT * INTO STRICT dataset_row
              FROM public.historical_datasets WHERE id = target_dataset_id;

            IF TG_OP = 'DELETE' THEN
                IF dataset_row.status = 'SEALED' THEN
                    RAISE EXCEPTION 'sealed historical dataset membership cannot be deleted'
                        USING ERRCODE = '55000';
                END IF;
                RETURN OLD;
            END IF;

            IF dataset_row.status <> 'BUILDING' THEN
                RAISE EXCEPTION 'membership may be added only to a BUILDING dataset'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO STRICT candle_row
              FROM public.candles WHERE id = NEW.candle_id;
            IF candle_row.instrument_id <> NEW.instrument_id
               OR candle_row.source <> dataset_row.source
               OR candle_row.interval_code <> dataset_row.interval_code
               OR candle_row.open_time < dataset_row.requested_start
               OR candle_row.open_time >= dataset_row.requested_end THEN
                RAISE EXCEPTION 'dataset membership does not match candle and dataset scope'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_historical_dataset_candles_validate
        BEFORE INSERT OR UPDATE OR DELETE ON public.historical_dataset_candles
        FOR EACH ROW EXECUTE FUNCTION public.validate_dataset_membership();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_indicator_candle()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            candle_row public.candles%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT candle_row FROM public.candles
             WHERE id = NEW.source_candle_id;
            IF NOT candle_row.is_closed
               OR candle_row.validation_status <> 'VALID'
               OR candle_row.instrument_id <> NEW.instrument_id THEN
                RAISE EXCEPTION 'indicator snapshot requires its matching valid completed candle'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_indicator_snapshots_valid_candle
        BEFORE INSERT ON public.indicator_snapshots
        FOR EACH ROW EXECUTE FUNCTION public.validate_indicator_candle();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_order_integrity()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            risk_row public.risk_decisions%ROWTYPE;
            intent_row public.trade_intents%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT risk_row FROM public.risk_decisions
             WHERE id = NEW.initial_risk_decision_id;
            SELECT * INTO STRICT intent_row FROM public.trade_intents
             WHERE id = NEW.trade_intent_id;

            IF risk_row.trade_intent_id <> NEW.trade_intent_id
               OR risk_row.decision_phase <> 'INITIAL'
               OR risk_row.decision NOT IN ('APPROVED', 'RESIZED')
               OR risk_row.approved_quantity <> NEW.requested_quantity
               OR risk_row.configuration_snapshot_id <> NEW.configuration_snapshot_id
               OR risk_row.portfolio_id <> NEW.portfolio_id
               OR intent_row.instrument_id <> NEW.instrument_id
               OR intent_row.side <> NEW.side THEN
                RAISE EXCEPTION 'order does not match its approved intent and risk decision'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_orders_integrity
        AFTER INSERT OR UPDATE ON public.orders
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_order_integrity();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_order_fill_integrity()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            target_order_id uuid;
            order_row public.orders%ROWTYPE;
            fill_row public.fills%ROWTYPE;
            open_row public.executable_open_observations%ROWTYPE;
            fill_count bigint;
        BEGIN
            target_order_id := CASE WHEN TG_TABLE_NAME = 'orders'
                THEN COALESCE(NEW.id, OLD.id) ELSE COALESCE(NEW.order_id, OLD.order_id) END;
            SELECT * INTO STRICT order_row FROM public.orders WHERE id = target_order_id;
            SELECT count(*) INTO fill_count FROM public.fills WHERE order_id = target_order_id;

            IF order_row.status = 'FILLED' AND fill_count <> 1 THEN
                RAISE EXCEPTION 'a FILLED order must have exactly one fill'
                    USING ERRCODE = '23514';
            ELSIF order_row.status <> 'FILLED' AND fill_count <> 0 THEN
                RAISE EXCEPTION 'a non-FILLED order cannot have a fill'
                    USING ERRCODE = '23514';
            END IF;

            IF fill_count = 1 THEN
                SELECT * INTO STRICT fill_row FROM public.fills
                 WHERE order_id = target_order_id;
                SELECT * INTO STRICT open_row FROM public.executable_open_observations
                 WHERE id = fill_row.executable_open_observation_id;
                IF fill_row.portfolio_id <> order_row.portfolio_id
                   OR fill_row.instrument_id <> order_row.instrument_id
                   OR fill_row.side <> order_row.side
                   OR fill_row.quantity <> order_row.final_quantity
                   OR fill_row.fill_time <> open_row.opening_timestamp
                   OR fill_row.reference_open_price <> open_row.executable_reference_open_price
                   OR fill_row.instrument_id <> open_row.instrument_id
                   OR fill_row.notional <> fill_row.quantity * fill_row.fill_price THEN
                    RAISE EXCEPTION 'fill does not match order or executable-open observation'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_orders_fill_integrity
        AFTER INSERT OR UPDATE ON public.orders
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_order_fill_integrity();

        CREATE CONSTRAINT TRIGGER trg_fills_order_integrity
        AFTER INSERT OR UPDATE OR DELETE ON public.fills
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.validate_order_fill_integrity();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.protect_processing_guard_identity()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF NEW.event_identity <> OLD.event_identity
               OR NEW.backtest_run_id IS DISTINCT FROM OLD.backtest_run_id
               OR NEW.paper_session_id IS DISTINCT FROM OLD.paper_session_id
               OR NEW.instrument_id <> OLD.instrument_id
               OR NEW.interval_code <> OLD.interval_code
               OR NEW.event_phase <> OLD.event_phase
               OR NEW.boundary_open_time <> OLD.boundary_open_time
               OR NEW.completed_candle_id IS DISTINCT FROM OLD.completed_candle_id
               OR NEW.executable_open_observation_id IS DISTINCT FROM OLD.executable_open_observation_id
               OR NEW.payload_checksum <> OLD.payload_checksum THEN
                RAISE EXCEPTION 'processing event guard identity and payload are immutable'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_processing_event_guards_identity
        BEFORE UPDATE ON public.processing_event_guards
        FOR EACH ROW EXECUTE FUNCTION public.protect_processing_guard_identity();

        CREATE TRIGGER trg_processing_event_guards_no_delete
        BEFORE DELETE ON public.processing_event_guards
        FOR EACH ROW EXECUTE FUNCTION public.prevent_row_mutation();
        """
    )

    op.execute(
        """
        CREATE FUNCTION public.validate_kill_switch_event()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            related_row public.kill_switch_events%ROWTYPE;
        BEGIN
            IF NEW.event_type = 'ACTIVATED' THEN
                IF NEW.related_event_id IS NOT NULL THEN
                    RAISE EXCEPTION 'activation cannot reference a prior event'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;

            SELECT * INTO STRICT related_row FROM public.kill_switch_events
             WHERE id = NEW.related_event_id;
            IF related_row.portfolio_id <> NEW.portfolio_id
               OR related_row.activation_cycle_id <> NEW.activation_cycle_id
               OR NEW.occurred_at < related_row.occurred_at THEN
                RAISE EXCEPTION 'kill-switch event relation is out of cycle or order'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.event_type IN ('ACKNOWLEDGED', 'RESET_REQUESTED')
               AND related_row.event_type <> 'ACTIVATED' THEN
                RAISE EXCEPTION 'acknowledgement/reset request must reference activation'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.event_type IN ('RESET_APPROVED', 'RESET_REJECTED')
               AND related_row.event_type <> 'RESET_REQUESTED' THEN
                RAISE EXCEPTION 'reset result must reference reset request'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_kill_switch_events_order
        BEFORE INSERT ON public.kill_switch_events
        FOR EACH ROW EXECUTE FUNCTION public.validate_kill_switch_event();
        """
    )

    op.execute(
        """
        INSERT INTO public.instruments
            (id, canonical_symbol, base_asset, quote_asset, market_type,
             active, created_at, retired_at)
        VALUES
            ('00000000-0000-5000-8000-000000000001', 'BTC/USDT', 'BTC', 'USDT',
             'SPOT', true, '2026-01-01 00:00:00+00', NULL),
            ('00000000-0000-5000-8000-000000000002', 'ETH/USDT', 'ETH', 'USDT',
             'SPOT', true, '2026-01-01 00:00:00+00', NULL)
        ON CONFLICT (canonical_symbol) DO NOTHING;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.instruments
                 WHERE id = '00000000-0000-5000-8000-000000000001'
                   AND canonical_symbol = 'BTC/USDT'
                   AND base_asset = 'BTC' AND quote_asset = 'USDT'
                   AND market_type = 'SPOT'
            ) OR NOT EXISTS (
                SELECT 1 FROM public.instruments
                 WHERE id = '00000000-0000-5000-8000-000000000002'
                   AND canonical_symbol = 'ETH/USDT'
                   AND base_asset = 'ETH' AND quote_asset = 'USDT'
                   AND market_type = 'SPOT'
            ) THEN
                RAISE EXCEPTION 'instrument seed identity conflicts with existing data';
            END IF;
        END;
        $$;

        INSERT INTO public.strategy_definitions
            (id, strategy_name, strategy_version, implementation_class,
             ruleset_document_checksum, definition, active, created_at, retired_at)
        VALUES
            ('00000000-0000-5000-8000-000000000100',
             'vwap_momentum', '1.0.0', 'VwapMomentumStrategy',
             decode('cd071ea58b14331ab7f593ea6a95e265d5df7a8101afb238350238efbc68d6a8', 'hex'),
             '{"specification":"docs/STRATEGY_VWAP_MOMENTUM.md",'
             '"strategy_name":"vwap_momentum","strategy_version":"1.0.0"}'::jsonb,
             true, '2026-01-01 00:00:00+00', NULL)
        ON CONFLICT (strategy_name, strategy_version) DO NOTHING;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.strategy_definitions
                 WHERE id = '00000000-0000-5000-8000-000000000100'
                   AND strategy_name = 'vwap_momentum'
                   AND strategy_version = '1.0.0'
                   AND ruleset_document_checksum =
                       decode('cd071ea58b14331ab7f593ea6a95e265d5df7a8101afb238350238efbc68d6a8', 'hex')
            ) THEN
                RAISE EXCEPTION 'strategy seed identity conflicts with existing data';
            END IF;
        END;
        $$;
        """
    )


def downgrade() -> None:
    """Revert the schema changes."""
    op.execute("DROP TRIGGER trg_kill_switch_events_order ON public.kill_switch_events")
    op.execute("DROP FUNCTION public.validate_kill_switch_event()")
    op.execute(
        "DROP TRIGGER trg_processing_event_guards_no_delete ON public.processing_event_guards"
    )
    op.execute(
        "DROP TRIGGER trg_processing_event_guards_identity ON public.processing_event_guards"
    )
    op.execute("DROP FUNCTION public.protect_processing_guard_identity()")
    op.execute("DROP TRIGGER trg_fills_order_integrity ON public.fills")
    op.execute("DROP TRIGGER trg_orders_fill_integrity ON public.orders")
    op.execute("DROP FUNCTION public.validate_order_fill_integrity()")
    op.execute("DROP TRIGGER trg_orders_integrity ON public.orders")
    op.execute("DROP FUNCTION public.validate_order_integrity()")
    op.execute("DROP TRIGGER trg_indicator_snapshots_valid_candle ON public.indicator_snapshots")
    op.execute("DROP FUNCTION public.validate_indicator_candle()")
    op.execute(
        "DROP TRIGGER trg_historical_dataset_candles_validate ON public.historical_dataset_candles"
    )
    op.execute("DROP FUNCTION public.validate_dataset_membership()")
    op.execute("DROP TRIGGER trg_historical_datasets_sealed ON public.historical_datasets")
    op.execute("DROP FUNCTION public.protect_sealed_dataset()")

    immutable_tables = (
        "instrument_rule_versions",
        "configuration_snapshots",
        "candles",
        "candle_source_observations",
        "indicator_snapshots",
        "strategy_evaluations",
        "risk_decisions",
        "executable_open_observations",
        "fills",
        "balance_ledger_entries",
        "portfolio_snapshots",
        "kill_switch_events",
        "audit_events",
        "application_events",
    )
    for table_name in immutable_tables:
        op.execute(f"DROP TRIGGER trg_{table_name}_immutable ON public.{table_name}")
    op.execute("DROP FUNCTION public.prevent_row_mutation()")
    op.drop_constraint(
        "uq_kill_switch_events_cycle_type",
        "kill_switch_events",
        type_="unique",
    )
