"""Pure comparison of immutable trading facts and rebuildable projections."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from json import dumps
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Finding:
    code: str
    entity_type: str
    entity_id: UUID | None
    field: str
    expected: str
    observed: str
    repairable: bool = False

    @property
    def key(self) -> str:
        return f"{self.code}:{self.entity_id}:{self.field}"


@dataclass(frozen=True, slots=True)
class OrderFact:
    id: UUID
    client_id: str
    status: str
    side: str
    quantity: Decimal | None
    due_open_time: str
    instrument_id: UUID


@dataclass(frozen=True, slots=True)
class FillFact:
    id: UUID
    order_id: UUID
    side: str
    instrument_id: UUID
    quantity: Decimal
    notional: Decimal
    fee: Decimal
    fee_asset: str
    fill_price: Decimal | None = None
    base_asset: str | None = None
    quote_asset: str | None = None


@dataclass(frozen=True, slots=True)
class LedgerFact:
    id: UUID
    sequence: int
    fill_id: UUID | None
    order_id: UUID | None
    entry_type: str
    asset: str
    bucket: str
    amount: Decimal
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class BalanceFact:
    asset: str
    available: Decimal
    reserved: Decimal
    last_sequence: int
    projection_checksum: bytes | None = None


@dataclass(frozen=True, slots=True)
class PositionFact:
    id: UUID
    instrument_id: UUID
    entry_fill_id: UUID
    exit_fill_id: UUID | None
    status: str
    opened_quantity: Decimal
    quantity: Decimal
    entry_price: Decimal
    realised_pnl: Decimal
    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    initial_risk: Decimal | None = None
    holding_count: int = 0
    last_counted_open: str | None = None


@dataclass(frozen=True, slots=True)
class CheckpointFact:
    id: UUID
    instrument_id: UUID
    phase: str
    close_status: str
    open_status: str
    close_guard_id: UUID | None
    open_guard_id: UUID | None
    next_open_time: str
    last_boundary: str | None


@dataclass(frozen=True, slots=True)
class GuardFact:
    id: UUID
    instrument_id: UUID
    phase: str
    status: str
    boundary_open_time: str


@dataclass(frozen=True, slots=True)
class Evidence:
    orders: tuple[OrderFact, ...]
    fills: tuple[FillFact, ...]
    ledger: tuple[LedgerFact, ...]
    balances: tuple[BalanceFact, ...]
    positions: tuple[PositionFact, ...]
    checkpoints: tuple[CheckpointFact, ...]
    guards: tuple[GuardFact, ...]
    reconstructed_positions: tuple[PositionFact, ...] | None
    reconstruction_error: str | None = None
    portfolio_id: UUID | None = None


def compare(evidence: Evidence) -> tuple[Finding, ...]:
    """Compare exact facts at one ledger cut; never mutate evidence."""
    findings: list[Finding] = []

    def add(
        code: str,
        entity: str,
        identity: UUID | None,
        field: str,
        expected: object,
        observed: object,
        *,
        repairable: bool = False,
    ) -> None:
        findings.append(
            Finding(code, entity, identity, field, str(expected), str(observed), repairable)
        )

    fills_by_order: dict[UUID, list[FillFact]] = defaultdict(list)
    fills_by_id = {fill.id: fill for fill in evidence.fills}
    for fill in evidence.fills:
        fills_by_order[fill.order_id].append(fill)
    order_by_id = {order.id: order for order in evidence.orders}
    for order in evidence.orders:
        matching = fills_by_order.get(order.id, [])
        wanted = 1 if order.status == "FILLED" else 0
        if len(matching) != wanted:
            add("ORDER_FILL_COUNT", "ORDER", order.id, "fill_count", wanted, len(matching))
        for fill in matching:
            if (
                fill.side != order.side
                or fill.instrument_id != order.instrument_id
                or fill.quantity != order.quantity
            ):
                add("FILL_ORDER_FACTS", "FILL", fill.id, "order_facts", "matching", "different")
    for fill in evidence.fills:
        if fill.order_id not in order_by_id:
            add("ORPHAN_FILL", "FILL", fill.id, "order_id", "existing order", fill.order_id)
        if fill.quote_asset is not None and fill.fee_asset != fill.quote_asset:
            add(
                "FILL_FEE_ASSET",
                "FILL",
                fill.id,
                "fee_asset",
                fill.quote_asset,
                fill.fee_asset,
            )
        if fill.fill_price is not None and fill.notional != fill.quantity * fill.fill_price:
            add(
                "FILL_NOTIONAL",
                "FILL",
                fill.id,
                "notional",
                fill.quantity * fill.fill_price,
                fill.notional,
            )

    for label, values in (
        ("ORDER_ID", [str(order.id) for order in evidence.orders]),
        ("CLIENT_ORDER_ID", [order.client_id for order in evidence.orders]),
        ("FILL_ID", [str(fill.id) for fill in evidence.fills]),
        ("LEDGER_ID", [str(entry.id) for entry in evidence.ledger]),
        ("LEDGER_SEQUENCE", [str(entry.sequence) for entry in evidence.ledger]),
        ("LEDGER_KEY", [entry.idempotency_key for entry in evidence.ledger]),
        ("FILL_ORDER", [str(fill.order_id) for fill in evidence.fills]),
        ("POSITION_ID", [str(position.id) for position in evidence.positions]),
        ("CHECKPOINT_ID", [str(checkpoint.id) for checkpoint in evidence.checkpoints]),
        ("GUARD_ID", [str(guard.id) for guard in evidence.guards]),
    ):
        for value, count in Counter(values).items():
            if count != 1:
                add("DUPLICATE_" + label, label, None, value, 1, count)

    ledger_by_fill: dict[UUID, list[LedgerFact]] = defaultdict(list)
    for entry in evidence.ledger:
        if entry.fill_id is not None:
            ledger_by_fill[entry.fill_id].append(entry)
            if entry.fill_id not in fills_by_id:
                add("ORPHAN_LEDGER", "LEDGER", entry.id, "fill_id", "existing fill", entry.fill_id)
    for fill in evidence.fills:
        entries = ledger_by_fill.get(fill.id, [])
        base_asset = fill.base_asset or next(
            (e.asset for e in entries if e.entry_type in {"BUY_ASSET", "SELL_ASSET"}), ""
        )
        expected = (
            {
                ("BUY_NOTIONAL", fill.fee_asset, "AVAILABLE"): -fill.notional,
                ("BUY_ASSET", base_asset, "AVAILABLE"): fill.quantity,
            }
            if fill.side == "BUY"
            else {
                ("SELL_ASSET", base_asset, "AVAILABLE"): -fill.quantity,
                ("SELL_PROCEEDS", fill.fee_asset, "AVAILABLE"): fill.notional,
            }
        )
        if fill.fee != 0:
            expected[("FEE", fill.fee_asset, "AVAILABLE")] = -fill.fee
        actual: dict[tuple[str, str, str], list[Decimal]] = defaultdict(list)
        for entry in entries:
            actual[(entry.entry_type, entry.asset, entry.bucket)].append(entry.amount)
            if entry.order_id != fill.order_id:
                add(
                    "LEDGER_ORDER_REFERENCE",
                    "LEDGER",
                    entry.id,
                    "order_id",
                    fill.order_id,
                    entry.order_id,
                )
        for semantic, amounts in actual.items():
            if len(amounts) > 1:
                add(
                    "DUPLICATE_FILL_LEDGER",
                    "FILL",
                    fill.id,
                    ":".join(semantic),
                    1,
                    len(amounts),
                )
        for semantic, amount in expected.items():
            observed = actual.pop(semantic, [])
            if observed != [amount]:
                add("FILL_LEDGER_MOVEMENT", "FILL", fill.id, ":".join(semantic), [amount], observed)
        if fill.side == "SELL":
            realised = actual.pop(("REALISED_PNL", fill.fee_asset, "REALISED_PNL"), [])
            if len(realised) != 1:
                add("REALISED_PNL_MOVEMENT", "FILL", fill.id, "realised_pnl", 1, len(realised))
        for semantic, amounts in actual.items():
            add("EXTRA_FILL_LEDGER", "FILL", fill.id, ":".join(semantic), "absent", amounts)

    expected_balances = {balance.asset: balance for balance in expected_balance_facts(evidence)}
    actual_balances = {balance.asset: balance for balance in evidence.balances}
    for asset in sorted(set(expected_balances) | set(actual_balances)):
        balance = actual_balances.get(asset)
        expected_balance = expected_balances.get(asset)
        expected_values = (
            None
            if expected_balance is None
            else (
                expected_balance.available,
                expected_balance.reserved,
                expected_balance.last_sequence,
            )
        )
        observed_values = (
            None
            if balance is None
            else (balance.available, balance.reserved, balance.last_sequence)
        )
        if expected_values != observed_values:
            add(
                "BALANCE_PROJECTION",
                "BALANCE",
                None,
                asset,
                expected_values,
                observed_values,
                repairable=expected_balance is not None,
            )
        if (
            balance is not None
            and balance.projection_checksum is not None
            and evidence.portfolio_id is not None
        ):
            expected_hash = _balance_checksum(
                evidence.portfolio_id,
                asset,
                balance.available,
                balance.reserved,
                balance.last_sequence,
            )
            if balance.projection_checksum != expected_hash:
                add(
                    "BALANCE_CHECKSUM",
                    "BALANCE",
                    None,
                    asset,
                    expected_hash.hex(),
                    balance.projection_checksum.hex(),
                    repairable=True,
                )

    if evidence.reconstruction_error is not None:
        add(
            "POSITION_RECONSTRUCTION",
            "POSITION",
            None,
            "fills",
            "valid round trips",
            evidence.reconstruction_error,
        )
    elif evidence.reconstructed_positions is not None:
        expected_positions = {item.id: item for item in evidence.reconstructed_positions}
        actual_positions = {item.id: item for item in evidence.positions}
        for identity in sorted(set(expected_positions) | set(actual_positions)):
            expected_position = expected_positions.get(identity)
            actual_position = actual_positions.get(identity)
            if expected_position != actual_position:
                add(
                    "POSITION_PROJECTION",
                    "POSITION",
                    identity,
                    "fill_derived",
                    expected_position,
                    actual_position,
                    repairable=(
                        expected_position is not None
                        and actual_position is not None
                        and expected_position.instrument_id == actual_position.instrument_id
                        and expected_position.entry_fill_id == actual_position.entry_fill_id
                        and expected_position.opened_quantity == actual_position.opened_quantity
                        and expected_position.entry_price == actual_position.entry_price
                        and expected_position.stop_price == actual_position.stop_price
                        and expected_position.target_price == actual_position.target_price
                        and expected_position.initial_risk == actual_position.initial_risk
                    ),
                )
        for position in evidence.reconstructed_positions:
            if position.exit_fill_id is None:
                continue
            realised = [
                entry.amount
                for entry in ledger_by_fill.get(position.exit_fill_id, [])
                if entry.entry_type == "REALISED_PNL" and entry.bucket == "REALISED_PNL"
            ]
            if realised != [position.realised_pnl]:
                add(
                    "REALISED_PNL_AMOUNT",
                    "POSITION",
                    position.id,
                    "realised_pnl",
                    position.realised_pnl,
                    realised,
                )
    active: Counter[UUID] = Counter()
    for position in evidence.positions:
        if position.quantity < 0:
            add("NEGATIVE_POSITION", "POSITION", position.id, "quantity", ">=0", position.quantity)
        if position.status in {"OPEN", "EXIT_PENDING"}:
            active[position.instrument_id] += 1
    for instrument, count in active.items():
        if count > 1:
            add("MULTIPLE_ACTIVE_POSITIONS", "POSITION", instrument, "active_count", 1, count)

    guards = {guard.id: guard for guard in evidence.guards}
    for checkpoint in evidence.checkpoints:
        if checkpoint.close_status == "COMPLETED" and checkpoint.close_guard_id is None:
            add(
                "CLOSE_CHECKPOINT",
                "CHECKPOINT",
                checkpoint.id,
                "close_guard",
                "completed CLOSE",
                "absent",
            )
        if checkpoint.open_status == "COMPLETED" and checkpoint.open_guard_id is None:
            add(
                "OPEN_CHECKPOINT",
                "CHECKPOINT",
                checkpoint.id,
                "open_guard",
                "completed OPEN",
                "absent",
            )
        if checkpoint.close_guard_id is not None:
            guard = guards.get(checkpoint.close_guard_id)
            if guard is None or guard.phase != "CLOSE" or guard.status != "COMPLETED":
                add(
                    "CLOSE_CHECKPOINT",
                    "CHECKPOINT",
                    checkpoint.id,
                    "close_guard",
                    "completed CLOSE",
                    guard,
                )
        if checkpoint.open_guard_id is not None:
            guard = guards.get(checkpoint.open_guard_id)
            if guard is None or guard.phase != "OPEN" or guard.status != "COMPLETED":
                add(
                    "OPEN_CHECKPOINT",
                    "CHECKPOINT",
                    checkpoint.id,
                    "open_guard",
                    "completed OPEN",
                    guard,
                )
        if checkpoint.phase == "OPEN" and checkpoint.close_status != "COMPLETED":
            add(
                "PHASE_CHECKPOINT",
                "CHECKPOINT",
                checkpoint.id,
                "close_status",
                "COMPLETED",
                checkpoint.close_status,
            )
        if checkpoint.phase == "OPEN" and checkpoint.open_status == "COMPLETED":
            add(
                "PHASE_CHECKPOINT",
                "CHECKPOINT",
                checkpoint.id,
                "open_status",
                "PENDING",
                checkpoint.open_status,
            )
        if checkpoint.open_status == "COMPLETED" and checkpoint.last_boundary is not None:
            pending = [
                order.id
                for order in evidence.orders
                if order.instrument_id == checkpoint.instrument_id
                and order.status in {"PENDING", "DUE"}
                and order.due_open_time <= checkpoint.last_boundary
            ]
            if pending:
                add(
                    "DUE_ORDER_CHECKPOINT",
                    "CHECKPOINT",
                    checkpoint.id,
                    "pending_orders",
                    "none",
                    pending,
                )
    return tuple(sorted(findings, key=lambda item: item.key))


def expected_balance_facts(evidence: Evidence) -> tuple[BalanceFact, ...]:
    """Rebuild the balance cache from immutable ledger movements at the cut."""
    totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    last_by_asset: dict[str, int] = defaultdict(int)
    for entry in evidence.ledger:
        if entry.bucket in {"AVAILABLE", "RESERVED"}:
            totals[(entry.asset, entry.bucket)] += entry.amount
            last_by_asset[entry.asset] = max(last_by_asset[entry.asset], entry.sequence)
    return tuple(
        BalanceFact(
            asset,
            totals[(asset, "AVAILABLE")],
            totals[(asset, "RESERVED")],
            last_by_asset[asset],
            None
            if evidence.portfolio_id is None
            else _balance_checksum(
                evidence.portfolio_id,
                asset,
                totals[(asset, "AVAILABLE")],
                totals[(asset, "RESERVED")],
                last_by_asset[asset],
            ),
        )
        for asset in sorted(last_by_asset)
    )


def _balance_checksum(
    portfolio_id: UUID, asset: str, available: Decimal, reserved: Decimal, sequence: int
) -> bytes:
    payload = "\x1f".join(
        (
            str(portfolio_id),
            asset,
            _decimal_text(available),
            _decimal_text(reserved),
            str(sequence),
        )
    )
    return sha256(payload.encode()).digest()


def checksum(value: object) -> bytes:
    return sha256(
        dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).digest()


def _decimal_text(value: Decimal) -> str:
    return "0" if value == 0 else format(value.normalize(), "f")


__all__ = [
    "BalanceFact",
    "CheckpointFact",
    "Evidence",
    "FillFact",
    "Finding",
    "GuardFact",
    "LedgerFact",
    "OrderFact",
    "PositionFact",
    "checksum",
    "compare",
    "expected_balance_facts",
]
