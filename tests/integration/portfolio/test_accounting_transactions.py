"""Atomic fill, ledger, balance, position and snapshot integration tests."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.models.market_data import BTC_USDT, CandleValidationStatus
from app.domain.models.orders import Fill, SimulatedOrder
from app.domain.models.portfolio import PositionStatus
from app.domain.value_objects.identifiers import AuditEventId, PortfolioId
from app.domain.value_objects.time import CandleInterval
from app.infrastructure.repositories.portfolio.unit_of_work import PortfolioTransactionError
from app.portfolio.balances import InsufficientBalanceError
from tests.integration.portfolio.conftest import PortfolioHarness, opening_deposit_authority


def apply_case(harness: PortfolioHarness, case):  # type: ignore[no-untyped-def]
    assert isinstance(case.order, SimulatedOrder)
    assert isinstance(case.fill, Fill)
    with harness.unit_of_work_factory() as unit_of_work:
        return unit_of_work.apply_due_fill(
            completed_order=case.order,
            fill=case.fill,
            executable_open_observation_id=case.observation_id,
        )


def scalar_count(harness: PortfolioHarness, table: str) -> int:
    permitted = {
        "application_events",
        "audit_events",
        "balance_ledger_entries",
        "fills",
        "portfolio_balances",
        "portfolio_snapshots",
        "positions",
    }
    if table not in permitted:
        raise ValueError("unexpected test table")
    value = harness.connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
    assert isinstance(value, int)
    return value


def test_opening_deposit_is_audited_append_only_and_projected(
    portfolio_harness: PortfolioHarness,
) -> None:
    paper_portfolio_id = PortfolioId.from_string(
        "20000000-0000-4000-8000-000000000010"
    )
    portfolio_harness.connection.execute(
        text(
            """
            INSERT INTO paper_portfolios
                (id, portfolio_key, portfolio_kind, quote_asset, status,
                 kill_switch_active, created_at, updated_at, closed_at)
            VALUES
                (:id, 'phase-10-paper', 'PAPER', 'USDT', 'CREATED', false,
                 '2024-01-01 00:00:00+00', '2024-01-01 00:00:00+00', NULL)
            """
        ),
        {"id": paper_portfolio_id.value},
    )
    authority = replace(
        opening_deposit_authority(),
        audit_event_id=AuditEventId.from_string(
            "a1000000-0000-4000-8000-000000000010"
        ),
        portfolio_id=paper_portfolio_id,
        idempotency_key="phase-10-paper-opening-deposit",
        occurred_at=datetime(2024, 1, 1, tzinfo=UTC),
    )
    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        unit_of_work.record_opening_deposit(authority)

    ledger = portfolio_harness.connection.execute(
        text(
            """
            SELECT asset_code, bucket, entry_type, amount, audit_event_id
            FROM balance_ledger_entries WHERE portfolio_id = :portfolio_id
            """
        ),
        {"portfolio_id": paper_portfolio_id.value},
    ).one()
    balance = portfolio_harness.connection.execute(
        text(
            """
            SELECT asset_code, available_amount, reserved_amount
            FROM portfolio_balances WHERE portfolio_id = :portfolio_id
            """
        ),
        {"portfolio_id": paper_portfolio_id.value},
    ).one()

    assert ledger.asset_code == "USDT"
    assert ledger.bucket == "AVAILABLE"
    assert ledger.entry_type == "DEPOSIT"
    assert ledger.amount == Decimal("1000")
    assert ledger.audit_event_id is not None
    assert balance.available_amount == Decimal("1000")
    assert balance.reserved_amount == Decimal(0)
    assert scalar_count(portfolio_harness, "audit_events") == 1


def test_opening_deposit_replay_does_not_duplicate_cash_or_ledger(
    portfolio_harness: PortfolioHarness,
) -> None:
    authority = opening_deposit_authority()
    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        first = unit_of_work.record_opening_deposit(authority)
    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        replay = unit_of_work.record_opening_deposit(authority)

    assert replay == first
    assert replay[0].available == Decimal("1000")
    assert scalar_count(portfolio_harness, "balance_ledger_entries") == 1
    assert scalar_count(portfolio_harness, "audit_events") == 1


def test_buy_fill_commits_all_accounting_and_position_effects(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    buy = portfolio_harness.prepare_buy()
    result = apply_case(portfolio_harness, buy)

    assert result.duplicate_replay is False
    assert result.position.status is PositionStatus.OPEN
    assert result.position.completed_holding_candles == 0
    assert result.position.fixed_stop_price == Decimal("97.02")
    assert result.position.fixed_target_price == Decimal("106.02")
    assert result.position.monetary_risk == Decimal("3")
    assert result.snapshot.equity == Decimal("999.89998")
    assert result.snapshot.gross_exposure == Decimal("100.02")
    assert scalar_count(portfolio_harness, "fills") == 1
    assert scalar_count(portfolio_harness, "balance_ledger_entries") == 4
    assert scalar_count(portfolio_harness, "positions") == 1
    assert scalar_count(portfolio_harness, "portfolio_snapshots") == 1
    status = portfolio_harness.connection.execute(
        text("SELECT status FROM orders WHERE id = :id"),
        {"id": result.fill.order_id.value},
    ).scalar_one()
    assert status == "FILLED"


def test_sell_fill_closes_position_with_exact_net_realised_pnl(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    buy = portfolio_harness.prepare_buy()
    buy_result = apply_case(portfolio_harness, buy)
    sell = portfolio_harness.prepare_sell()
    sell_result = apply_case(portfolio_harness, sell)

    assert buy_result.fill.price == Decimal("100.02")
    assert sell_result.fill.price == Decimal("109.97")
    assert sell_result.position.status is PositionStatus.CLOSED
    assert sell_result.position.quantity == Decimal(0)
    assert sell_result.position.realised_profit_and_loss == Decimal("9.74001")
    balances = {balance.asset: balance.available for balance in sell_result.balances}
    assert balances == {"BTC": Decimal(0), "USDT": Decimal("1009.74001")}
    assert sell_result.snapshot.equity == Decimal("1009.74001")
    assert sell_result.snapshot.realised_profit_and_loss == Decimal("9.74001")
    assert sell_result.snapshot.unrealised_profit_and_loss == Decimal(0)
    assert sell_result.snapshot.gross_exposure == Decimal(0)


def test_insufficient_balance_rolls_back_fill_and_all_effects(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit(Decimal("100"))
    buy = portfolio_harness.prepare_buy()

    with pytest.raises(InsufficientBalanceError):
        apply_case(portfolio_harness, buy)

    assert scalar_count(portfolio_harness, "fills") == 0
    assert scalar_count(portfolio_harness, "positions") == 0
    assert scalar_count(portfolio_harness, "balance_ledger_entries") == 1
    assert scalar_count(portfolio_harness, "portfolio_snapshots") == 0


def test_exception_after_fill_application_rolls_back_entire_unit(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    buy = portfolio_harness.prepare_buy()
    assert isinstance(buy.order, SimulatedOrder)
    assert isinstance(buy.fill, Fill)

    with (
        pytest.raises(RuntimeError, match="injected rollback"),
        portfolio_harness.unit_of_work_factory() as unit_of_work,
    ):
        unit_of_work.apply_due_fill(
            completed_order=buy.order,
            fill=buy.fill,
            executable_open_observation_id=buy.observation_id,
        )
        raise RuntimeError("injected rollback")

    assert scalar_count(portfolio_harness, "fills") == 0
    assert scalar_count(portfolio_harness, "positions") == 0
    assert scalar_count(portfolio_harness, "balance_ledger_entries") == 1
    status = portfolio_harness.connection.execute(
        text("SELECT status FROM orders WHERE id = :id"),
        {"id": buy.order.order_id.value},
    ).scalar_one()
    assert status == "PENDING"


def test_duplicate_fill_replay_cannot_apply_ledger_twice(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    buy = portfolio_harness.prepare_buy()
    first = apply_case(portfolio_harness, buy)
    counts_before = {
        table: scalar_count(portfolio_harness, table)
        for table in (
            "application_events",
            "balance_ledger_entries",
            "fills",
            "portfolio_balances",
            "portfolio_snapshots",
            "positions",
        )
    }

    replay = apply_case(portfolio_harness, buy)

    assert first.fill == replay.fill
    assert replay.duplicate_replay is True
    assert {
        table: scalar_count(portfolio_harness, table) for table in counts_before
    } == counts_before
    assert replay.balances == first.balances


def test_repository_duplicate_ledger_group_is_idempotent(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    buy = portfolio_harness.prepare_buy()
    applied = apply_case(portfolio_harness, buy)
    before = scalar_count(portfolio_harness, "balance_ledger_entries")

    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        duplicate = unit_of_work.ledger.add_group(applied.ledger_group)

    assert duplicate == applied.ledger_group
    assert scalar_count(portfolio_harness, "balance_ledger_entries") == before


def test_second_buy_cannot_scale_into_active_position(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    first = portfolio_harness.prepare_buy()
    apply_case(portfolio_harness, first)
    second = portfolio_harness.prepare_second_buy()

    with pytest.raises((PortfolioTransactionError, ValueError), match=r"scaling|active"):
        apply_case(portfolio_harness, second)

    assert scalar_count(portfolio_harness, "fills") == 1
    assert scalar_count(portfolio_harness, "positions") == 1


def test_balances_and_positions_reconstruct_exactly_from_authorities(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    apply_case(portfolio_harness, portfolio_harness.prepare_buy())
    apply_case(portfolio_harness, portfolio_harness.prepare_sell())

    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        ledger = unit_of_work.ledger.list_for_portfolio(portfolio_harness.portfolio_id)
        balances = unit_of_work.balances.assert_matches_ledger(
            portfolio_harness.portfolio_id,
            ledger,
        )
        positions = unit_of_work.positions.assert_matches_fills(
            portfolio_harness.portfolio_id
        )

    assert {balance.asset: balance.available for balance in balances} == {
        "BTC": Decimal(0),
        "USDT": Decimal("1009.74001"),
    }
    assert len(positions) == 1
    assert positions[0].status is PositionStatus.CLOSED
    assert positions[0].realised_profit_and_loss == Decimal("9.74001")


def test_holding_progress_is_persisted_idempotent_and_reconstructible(
    portfolio_harness: PortfolioHarness,
) -> None:
    portfolio_harness.deposit()
    applied = apply_case(portfolio_harness, portfolio_harness.prepare_buy())
    position_id = applied.position.position_id

    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        first = unit_of_work.positions.increment_holding(
            position_id=position_id,
            event=holding_event(applied.fill.filled_at, 1),
            recorded_at=applied.fill.filled_at + timedelta(minutes=15),
        )
    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        replay = unit_of_work.positions.increment_holding(
            position_id=position_id,
            event=holding_event(applied.fill.filled_at, 1),
            recorded_at=applied.fill.filled_at + timedelta(minutes=15),
        )
    assert first.completed_holding_candles == 1
    assert replay.completed_holding_candles == 1

    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        position = replay
        for number in range(2, 17):
            position = unit_of_work.positions.increment_holding(
                position_id=position_id,
                event=holding_event(applied.fill.filled_at, number),
                recorded_at=applied.fill.filled_at + timedelta(minutes=15 * number),
            )
    assert position.completed_holding_candles == 16

    with portfolio_harness.unit_of_work_factory() as unit_of_work:
        reconstructed = unit_of_work.positions.assert_matches_fills(
            portfolio_harness.portfolio_id
        )
    assert reconstructed[0].completed_holding_candles == 16


def holding_event(entry_at, number: int):  # type: ignore[no-untyped-def]
    opening = entry_at + timedelta(minutes=15 * (number - 1))
    return CompletedCandleEvent(
        instrument=BTC_USDT,
        interval=CandleInterval.FIFTEEN_MINUTES,
        open_timestamp=opening,
        close_timestamp=opening + timedelta(minutes=15),
        open=Decimal("100"),
        high=Decimal("101"),
        low=Decimal("99"),
        close=Decimal("100.5"),
        volume=Decimal("10"),
        source_identity=f"holding-integration-{number}",
        closed=True,
        validation_status=CandleValidationStatus.VALIDATED,
    )
