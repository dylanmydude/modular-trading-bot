from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest

from app.domain.services.reconciliation import (
    BalanceFact,
    CheckpointFact,
    Evidence,
    FillFact,
    LedgerFact,
    OrderFact,
    PositionFact,
    compare,
    expected_balance_facts,
)


def valid_evidence() -> Evidence:
    order_id, fill_id, instrument_id, position_id = (uuid4() for _ in range(4))
    return Evidence(
        orders=(
            OrderFact(
                order_id,
                "stable-order",
                "FILLED",
                "BUY",
                Decimal("2"),
                "2024-01-01T00:15:00+00:00",
                instrument_id,
            ),
        ),
        fills=(
            FillFact(
                fill_id,
                order_id,
                "BUY",
                instrument_id,
                Decimal("2"),
                Decimal("20"),
                Decimal("0.1"),
                "USDT",
                Decimal("10"),
                "BTC",
                "USDT",
            ),
        ),
        ledger=(
            LedgerFact(
                uuid4(), 1, None, None, "DEPOSIT", "USDT", "AVAILABLE", Decimal("100"), "deposit"
            ),
            LedgerFact(
                uuid4(),
                2,
                fill_id,
                order_id,
                "BUY_NOTIONAL",
                "USDT",
                "AVAILABLE",
                Decimal("-20"),
                "buy-notional",
            ),
            LedgerFact(
                uuid4(),
                3,
                fill_id,
                order_id,
                "BUY_ASSET",
                "BTC",
                "AVAILABLE",
                Decimal("2"),
                "buy-asset",
            ),
            LedgerFact(
                uuid4(), 4, fill_id, order_id, "FEE", "USDT", "AVAILABLE", Decimal("-0.1"), "fee"
            ),
        ),
        balances=(
            BalanceFact("BTC", Decimal("2"), Decimal(0), 3),
            BalanceFact("USDT", Decimal("79.9"), Decimal(0), 4),
        ),
        positions=(
            PositionFact(
                position_id,
                instrument_id,
                fill_id,
                None,
                "OPEN",
                Decimal("2"),
                Decimal("2"),
                Decimal("10"),
                Decimal(0),
            ),
        ),
        checkpoints=(),
        guards=(),
        reconstructed_positions=(
            PositionFact(
                position_id,
                instrument_id,
                fill_id,
                None,
                "OPEN",
                Decimal("2"),
                Decimal("2"),
                Decimal("10"),
                Decimal(0),
            ),
        ),
    )


def codes(evidence: Evidence) -> set[str]:
    return {finding.code for finding in compare(evidence)}


def test_exact_valid_reconciliation() -> None:
    assert compare(valid_evidence()) == ()


def test_incorrect_stored_target_is_detected_against_configured_reconstruction() -> None:
    evidence = valid_evidence()
    configured_target = Decimal("13.25")
    assert evidence.reconstructed_positions is not None
    reconstructed = replace(evidence.reconstructed_positions[0], target_price=configured_target)
    stored = replace(evidence.positions[0], target_price=Decimal("12"))
    findings = compare(
        replace(evidence, positions=(stored,), reconstructed_positions=(reconstructed,))
    )
    assert any(
        finding.code == "POSITION_PROJECTION"
        and finding.field == "fill_derived"
        and "target_price=Decimal('13.25')" in finding.expected
        and "target_price=Decimal('12')" in finding.observed
        and not finding.repairable
        for finding in findings
    )


def test_balance_reconstruction_uses_ledger_and_rejects_unbacked_asset() -> None:
    evidence = valid_evidence()
    corrupted = replace(
        evidence,
        balances=(
            replace(evidence.balances[0], available=Decimal("1")),
            *evidence.balances[1:],
            BalanceFact("ETH", Decimal(0), Decimal(0), 0),
        ),
    )
    assert expected_balance_facts(corrupted) == expected_balance_facts(evidence)
    findings = compare(corrupted)
    unbacked = next(
        item for item in findings if item.code == "BALANCE_PROJECTION" and item.field == "ETH"
    )
    assert unbacked.repairable is False


@pytest.mark.parametrize(
    "change,expected",
    [
        ("missing_fill", "ORDER_FILL_COUNT"),
        ("duplicate_fill", "ORDER_FILL_COUNT"),
        ("missing_ledger", "FILL_LEDGER_MOVEMENT"),
        ("duplicate_ledger", "DUPLICATE_FILL_LEDGER"),
        ("balance", "BALANCE_PROJECTION"),
        ("position", "POSITION_PROJECTION"),
        ("fee", "FILL_LEDGER_MOVEMENT"),
        ("notional", "FILL_NOTIONAL"),
        ("wrong_base_asset", "FILL_LEDGER_MOVEMENT"),
    ],
)
def test_mismatches(change: str, expected: str) -> None:
    evidence = valid_evidence()
    if change == "missing_fill":
        evidence = replace(evidence, fills=())
    elif change == "duplicate_fill":
        evidence = replace(
            evidence, fills=(*evidence.fills, replace(evidence.fills[0], id=uuid4()))
        )
    elif change == "missing_ledger":
        evidence = replace(evidence, ledger=evidence.ledger[:-1])
    elif change == "duplicate_ledger":
        evidence = replace(
            evidence,
            ledger=(
                *evidence.ledger,
                replace(evidence.ledger[-1], id=uuid4(), idempotency_key="fee-2"),
            ),
        )
    elif change == "balance":
        evidence = replace(
            evidence,
            balances=(replace(evidence.balances[0], available=Decimal("1")), evidence.balances[1]),
        )
    elif change == "position":
        evidence = replace(
            evidence, positions=(replace(evidence.positions[0], quantity=Decimal("1")),)
        )
    elif change == "notional":
        evidence = replace(evidence, fills=(replace(evidence.fills[0], notional=Decimal("21")),))
    elif change == "wrong_base_asset":
        evidence = replace(
            evidence,
            ledger=(
                evidence.ledger[0],
                evidence.ledger[1],
                replace(evidence.ledger[2], asset="ETH"),
                evidence.ledger[3],
            ),
        )
    else:
        evidence = replace(evidence, fills=(replace(evidence.fills[0], fee=Decimal("0.2")),))
    assert expected in codes(evidence)


def test_close_open_checkpoint_mismatch_and_due_order() -> None:
    evidence = valid_evidence()
    order = replace(evidence.orders[0], status="PENDING")
    checkpoint = CheckpointFact(
        uuid4(),
        order.instrument_id,
        "OPEN",
        "PENDING",
        "COMPLETED",
        uuid4(),
        uuid4(),
        "2024-01-01T00:30:00+00:00",
        "2024-01-01T00:15:00+00:00",
    )
    evidence = replace(evidence, orders=(order,), checkpoints=(checkpoint,))
    assert {
        "CLOSE_CHECKPOINT",
        "OPEN_CHECKPOINT",
        "PHASE_CHECKPOINT",
        "DUE_ORDER_CHECKPOINT",
    }.issubset(codes(evidence))


def test_realised_pnl_movement_must_match_fill_derived_position() -> None:
    evidence = valid_evidence()
    buy = evidence.fills[0]
    sell_order = OrderFact(
        uuid4(),
        "stable-sell",
        "FILLED",
        "SELL",
        Decimal("2"),
        "2024-01-01T00:30:00+00:00",
        buy.instrument_id,
    )
    sell = FillFact(
        uuid4(),
        sell_order.id,
        "SELL",
        buy.instrument_id,
        Decimal("2"),
        Decimal("24"),
        Decimal("0.1"),
        "USDT",
        Decimal("12"),
        "BTC",
        "USDT",
    )
    ledger = (
        *evidence.ledger,
        LedgerFact(
            uuid4(),
            5,
            sell.id,
            sell_order.id,
            "SELL_ASSET",
            "BTC",
            "AVAILABLE",
            Decimal("-2"),
            "sell-asset",
        ),
        LedgerFact(
            uuid4(),
            6,
            sell.id,
            sell_order.id,
            "SELL_PROCEEDS",
            "USDT",
            "AVAILABLE",
            Decimal("24"),
            "sell-proceeds",
        ),
        LedgerFact(
            uuid4(),
            7,
            sell.id,
            sell_order.id,
            "FEE",
            "USDT",
            "AVAILABLE",
            Decimal("-0.1"),
            "sell-fee",
        ),
        LedgerFact(
            uuid4(),
            8,
            sell.id,
            sell_order.id,
            "REALISED_PNL",
            "USDT",
            "REALISED_PNL",
            Decimal("99"),
            "wrong-pnl",
        ),
    )
    closed = replace(
        evidence.positions[0],
        exit_fill_id=sell.id,
        status="CLOSED",
        quantity=Decimal(0),
        realised_pnl=Decimal("3.8"),
    )
    evidence = replace(
        evidence,
        orders=(*evidence.orders, sell_order),
        fills=(*evidence.fills, sell),
        ledger=ledger,
        balances=(
            BalanceFact("BTC", Decimal(0), Decimal(0), 5),
            BalanceFact("USDT", Decimal("103.8"), Decimal(0), 7),
        ),
        positions=(closed,),
        reconstructed_positions=(closed,),
    )
    assert "REALISED_PNL_AMOUNT" in codes(evidence)


@pytest.mark.parametrize("status", ["REJECTED", "FAILED", "CANCELLED"])
def test_terminal_order_cannot_have_fill(status: str) -> None:
    evidence = valid_evidence()
    evidence = replace(evidence, orders=(replace(evidence.orders[0], status=status),))
    assert "ORDER_FILL_COUNT" in codes(evidence)


def test_negative_or_multiple_active_positions_are_detected() -> None:
    evidence = valid_evidence()
    second = replace(evidence.positions[0], id=uuid4())
    negative = replace(evidence.positions[0], quantity=Decimal("-1"))
    evidence = replace(evidence, positions=(negative, second))
    assert {"NEGATIVE_POSITION", "MULTIPLE_ACTIVE_POSITIONS"}.issubset(codes(evidence))


def test_duplicate_stable_identifiers_are_detected() -> None:
    evidence = valid_evidence()
    duplicate = replace(evidence.orders[0], id=uuid4())
    evidence = replace(evidence, orders=(*evidence.orders, duplicate))
    assert "DUPLICATE_CLIENT_ORDER_ID" in codes(evidence)


def test_completed_checkpoint_requires_its_guard_reference() -> None:
    evidence = valid_evidence()
    checkpoint = CheckpointFact(
        uuid4(),
        evidence.orders[0].instrument_id,
        "CLOSE",
        "PENDING",
        "COMPLETED",
        None,
        None,
        "2024-01-01T00:30:00+00:00",
        "2024-01-01T00:15:00+00:00",
    )
    assert "OPEN_CHECKPOINT" in codes(replace(evidence, checkpoints=(checkpoint,)))
