"""correct order fill integrity guard

Revision ID: 96ff90f39086
Revises: e81ddf8828ad
Create Date: 2026-08-14 14:02:54.783087
"""

from collections.abc import Sequence

from alembic import op

revision: str = "96ff90f39086"
down_revision: str | Sequence[str] | None = "e81ddf8828ad"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply the schema changes."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.validate_order_fill_integrity()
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
            IF TG_TABLE_NAME = 'orders' THEN
                target_order_id := CASE WHEN TG_OP = 'DELETE' THEN OLD.id ELSE NEW.id END;
            ELSE
                target_order_id := CASE
                    WHEN TG_OP = 'DELETE' THEN OLD.order_id ELSE NEW.order_id END;
            END IF;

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
        $$
        """
    )


def downgrade() -> None:
    """Revert the schema changes."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.validate_order_fill_integrity()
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
        $$
        """
    )
