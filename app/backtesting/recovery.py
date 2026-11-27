"""Deterministic restart reconstruction and immediate boundary consistency."""

import json
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.backtesting.replay_cursor import SealedReplayDataset, SealedReplayRepository
from app.domain.models.market_data import InstrumentId
from app.domain.models.portfolio import PortfolioSnapshot
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    PortfolioId,
    RunId,
    TradingContextId,
)
from app.indicators.engine import IndicatorEngine
from app.infrastructure.database.mappings.accounting import (
    BalanceLedgerEntryRow,
    PortfolioBalanceRow,
    PortfolioSnapshotRow,
    PositionRow,
)
from app.infrastructure.database.mappings.contexts_jobs import ProcessingCheckpointRow
from app.infrastructure.database.mappings.decisions_execution import (
    FillRow,
    OrderRow,
    RiskDecisionRow,
    StrategyEvaluationRow,
)
from app.infrastructure.database.mappings.market_data import HistoricalDatasetRow
from app.infrastructure.database.mappings.reference_configuration import (
    ConfigurationSnapshotRow,
)
from app.infrastructure.repositories.backtesting.processing import (
    ProcessingCheckpointRecord,
)
from app.infrastructure.repositories.portfolio.balances import (
    BalanceProjectionError,
    SqlAlchemyBalanceRepository,
)
from app.infrastructure.repositories.portfolio.fills import SqlAlchemyFillRepository
from app.infrastructure.repositories.portfolio.ledger import SqlAlchemyLedgerRepository
from app.infrastructure.repositories.portfolio.positions import (
    PositionProjectionError,
    SqlAlchemyPositionRepository,
)
from app.portfolio.snapshots import build_portfolio_snapshot
from app.risk.state import RiskState


class BoundaryConsistencyError(RuntimeError):
    """Raised before a checkpoint when immediate facts and projections differ."""


def recover_risk_state(
    *,
    session: Session,
    portfolio_id: PortfolioId,
    started_at: datetime,
) -> RiskState:
    """Rebuild shared daily/consecutive-loss state from committed accounting facts."""
    opening = session.scalar(
        select(BalanceLedgerEntryRow.amount).where(
            BalanceLedgerEntryRow.portfolio_id == portfolio_id.value,
            BalanceLedgerEntryRow.entry_type == "DEPOSIT",
        )
    )
    if opening is None:
        raise RuntimeError("simulated portfolio has no opening deposit")
    state = RiskState.start(
        portfolio_id=portfolio_id,
        current_equity=opening,
        started_at=started_at,
    )
    closed = tuple(
        session.scalars(
            select(PositionRow)
            .where(
                PositionRow.portfolio_id == portfolio_id.value,
                PositionRow.status == "CLOSED",
            )
            .order_by(PositionRow.closed_at, PositionRow.id)
        )
    )
    for position in closed:
        if position.closed_at is None:
            raise RuntimeError("closed position lacks completion time")
        equity = session.scalar(
            select(PortfolioSnapshotRow.equity)
            .where(
                PortfolioSnapshotRow.portfolio_id == portfolio_id.value,
                PortfolioSnapshotRow.as_of == position.closed_at,
            )
            .order_by(PortfolioSnapshotRow.last_ledger_sequence.desc())
            .limit(1)
        )
        if equity is None:
            raise RuntimeError("closed trade lacks its portfolio snapshot")
        state = state.record_completed_trade(
            net_realised_result=position.realised_pnl,
            completed_at=position.closed_at,
            current_equity=equity,
        )
    return state


def load_portfolio_snapshot(
    *,
    session: Session,
    context_id: TradingContextId,
    portfolio_id: PortfolioId,
    configuration_id: ConfigurationId,
    mark_prices: Mapping[InstrumentId, Decimal],
    observed_at: datetime,
) -> PortfolioSnapshot:
    """Build an exact current snapshot from ledger/fill projections without mutation."""
    balances = SqlAlchemyBalanceRepository(session).list(portfolio_id)
    positions = SqlAlchemyPositionRepository(session).list(portfolio_id)
    fills = SqlAlchemyFillRepository(session).list_for_portfolio(portfolio_id)
    entry_fees = {
        position.entry_fill_id: SqlAlchemyFillRepository(session)
        .get(position.entry_fill_id)
        .fee
        for position in positions
    }
    ledger = SqlAlchemyLedgerRepository(session).list_for_portfolio(portfolio_id)
    last_sequence = max(
        (entry.ledger_sequence or 0 for entry in ledger),
        default=0,
    )
    return build_portfolio_snapshot(
        portfolio_id=portfolio_id,
        context_id=context_id,
        configuration_id=configuration_id,
        quote_asset="USDT",
        balances=balances,
        positions=positions,
        fills=fills,
        mark_prices=mark_prices,
        entry_fees=entry_fees,
        as_of=observed_at,
        last_ledger_sequence=last_sequence,
    )


class BacktestRecoveryService:
    """Rebuild volatile indicator state solely from committed close checkpoints."""

    def __init__(
        self,
        *,
        replay_repository: SealedReplayRepository,
        dataset: SealedReplayDataset,
    ) -> None:
        self._replay = replay_repository
        self._dataset = dataset

    def rebuild_indicators(
        self,
        *,
        engine: IndicatorEngine,
        checkpoints: tuple[ProcessingCheckpointRecord, ...],
    ) -> dict[InstrumentId, Decimal]:
        """Replay only completed CLOSE facts and return their last visible marks."""
        checkpoint_by_instrument = {item.instrument: item for item in checkpoints}
        marks: dict[InstrumentId, Decimal] = {}
        boundary = self._dataset.requested_start + self._dataset.interval.duration
        while boundary <= self._dataset.requested_end:
            batch = self._replay.completed_close_batch(
                self._dataset.dataset_id,
                boundary,
            )
            for projection in batch:
                checkpoint = checkpoint_by_instrument.get(projection.event.instrument)
                if (
                    checkpoint is None
                    or checkpoint.last_completed_boundary is None
                    or projection.event.close_timestamp
                    > checkpoint.last_completed_boundary
                ):
                    continue
                engine.update(projection.event)
                marks[projection.event.instrument] = projection.event.close
            boundary += self._dataset.interval.duration
        return marks


class ImmediateBoundaryConsistencyChecker:
    """Verify due orders, fills, ledger and projections before checkpoint advance."""

    def check(
        self,
        *,
        session: Session,
        portfolio_id: PortfolioId,
        boundary_timestamp: datetime,
    ) -> bytes:
        due_rows = tuple(
            session.scalars(
                select(OrderRow)
                .where(
                    OrderRow.portfolio_id == portfolio_id.value,
                    OrderRow.due_open_time <= boundary_timestamp,
                )
                .order_by(OrderRow.due_open_time, OrderRow.side.desc(), OrderRow.id)
            )
        )
        for order in due_rows:
            fill_count = session.scalar(
                select(func.count(FillRow.id)).where(FillRow.order_id == order.id)
            )
            if order.status in {"PENDING", "DUE"}:
                raise BoundaryConsistencyError("a due order was not processed")
            if order.status == "FILLED" and fill_count != 1:
                raise BoundaryConsistencyError("filled order lacks its single complete fill")
            if order.status != "FILLED" and fill_count != 0:
                raise BoundaryConsistencyError("terminal non-filled order has a fill")

        ledger = SqlAlchemyLedgerRepository(session).list_for_portfolio(portfolio_id)
        try:
            SqlAlchemyBalanceRepository(session).assert_matches_ledger(
                portfolio_id,
                ledger,
            )
            expected_positions = SqlAlchemyPositionRepository(
                session
            ).reconstruct_from_fills(portfolio_id)
            actual_positions = SqlAlchemyPositionRepository(session).list(portfolio_id)
        except (BalanceProjectionError, PositionProjectionError) as error:
            raise BoundaryConsistencyError(str(error)) from error
        if len(expected_positions) != len(actual_positions):
            raise BoundaryConsistencyError("position projection count differs from fills")
        for expected, actual in zip(expected_positions, actual_positions, strict=True):
            structural_expected = (
                expected.position_id,
                expected.entry_fill_id,
                expected.exit_fill_id,
                expected.original_quantity,
                expected.quantity,
                expected.average_entry_price,
                expected.fixed_stop_price,
                expected.fixed_target_price,
                expected.completed_holding_candles,
                expected.last_counted_candle_open_timestamp,
                expected.status,
                expected.realised_profit_and_loss,
            )
            structural_actual = (
                actual.position_id,
                actual.entry_fill_id,
                actual.exit_fill_id,
                actual.original_quantity,
                actual.quantity,
                actual.average_entry_price,
                actual.fixed_stop_price,
                actual.fixed_target_price,
                actual.completed_holding_candles,
                actual.last_counted_candle_open_timestamp,
                actual.status,
                actual.realised_profit_and_loss,
            )
            if structural_actual != structural_expected:
                raise BoundaryConsistencyError("position projection differs from fills")

        fill_rows = tuple(
            session.scalars(
                select(FillRow)
                .where(FillRow.portfolio_id == portfolio_id.value)
                .order_by(FillRow.fill_time, FillRow.id)
            )
        )
        for fill in fill_rows:
            entry_types = tuple(
                session.scalars(
                    select(BalanceLedgerEntryRow.entry_type)
                    .where(BalanceLedgerEntryRow.fill_id == fill.id)
                    .order_by(BalanceLedgerEntryRow.entry_type)
                )
            )
            required = (
                {"BUY_ASSET", "BUY_NOTIONAL"}
                if fill.side == "BUY"
                else {"SELL_ASSET", "SELL_PROCEEDS"}
            )
            if not required.issubset(set(entry_types)):
                raise BoundaryConsistencyError("fill accounting ledger group is incomplete")
            if fill.fee_amount > 0 and "FEE" not in entry_types:
                raise BoundaryConsistencyError("fill fee ledger movement is missing")
        return _boundary_checksum(
            orders=due_rows,
            fills=fill_rows,
            balances=tuple(
                session.scalars(
                    select(PortfolioBalanceRow)
                    .where(PortfolioBalanceRow.portfolio_id == portfolio_id.value)
                    .order_by(PortfolioBalanceRow.asset_code)
                )
            ),
            positions=tuple(
                session.scalars(
                    select(PositionRow)
                    .where(PositionRow.portfolio_id == portfolio_id.value)
                    .order_by(PositionRow.opened_at, PositionRow.id)
                )
            ),
            boundary_timestamp=boundary_timestamp,
        )


def calculate_run_result_checksum(session: Session, run_id: RunId) -> bytes:
    """Hash committed deterministic facts without database sequence numbers."""
    from app.infrastructure.database.mappings.contexts_jobs import BacktestRunRow

    run = session.get(BacktestRunRow, run_id.value)
    if run is None:
        raise BoundaryConsistencyError("backtest run does not exist")
    dataset = session.get(HistoricalDatasetRow, run.historical_dataset_id)
    configuration = session.get(
        ConfigurationSnapshotRow,
        run.configuration_snapshot_id,
    )
    if (
        dataset is None
        or dataset.dataset_checksum is None
        or configuration is None
    ):
        raise BoundaryConsistencyError("run immutable inputs are incomplete")
    payload: dict[str, object] = {
        "dataset_checksum": dataset.dataset_checksum.hex(),
        "configuration_checksum": configuration.configuration_checksum.hex(),
        "evaluations": [
            row.evaluation_checksum.hex()
            for row in session.scalars(
                select(StrategyEvaluationRow)
                .where(StrategyEvaluationRow.backtest_run_id == run_id.value)
                .order_by(
                    StrategyEvaluationRow.signal_candle_close_time,
                    StrategyEvaluationRow.instrument_id,
                    StrategyEvaluationRow.id,
                )
            )
        ],
        "risk_decisions": [
            row.decision_checksum.hex()
            for row in session.scalars(
                select(RiskDecisionRow)
                .where(RiskDecisionRow.portfolio_id == run.portfolio_id)
                .order_by(RiskDecisionRow.created_at, RiskDecisionRow.id)
            )
        ],
        "orders": [
            {
                "client_order_id": row.client_order_id,
                "final_quantity": _decimal(row.final_quantity),
                "requested_quantity": _decimal(row.requested_quantity),
                "status": row.status,
            }
            for row in session.scalars(
                select(OrderRow)
                .where(OrderRow.portfolio_id == run.portfolio_id)
                .order_by(OrderRow.due_open_time, OrderRow.client_order_id)
            )
        ],
        "fills": [
            row.fill_checksum.hex()
            for row in session.scalars(
                select(FillRow)
                .where(FillRow.portfolio_id == run.portfolio_id)
                .order_by(FillRow.fill_time, FillRow.id)
            )
        ],
        "ledger": [
            {
                "amount": _decimal(row.amount),
                "asset": row.asset_code,
                "bucket": row.bucket,
                "idempotency_key": row.idempotency_key,
                "type": row.entry_type,
            }
            for row in session.scalars(
                select(BalanceLedgerEntryRow)
                .where(BalanceLedgerEntryRow.portfolio_id == run.portfolio_id)
                .order_by(BalanceLedgerEntryRow.idempotency_key)
            )
        ],
        "checkpoints": [
            {
                "close_guard": str(row.last_close_event_guard_id),
                "instrument_id": str(row.instrument_id),
                "last_boundary": (
                    None
                    if row.last_completed_boundary is None
                    else row.last_completed_boundary.isoformat()
                ),
                "open_guard": str(row.last_open_event_guard_id),
                "state_checksum": row.state_checksum.hex(),
            }
            for row in session.scalars(
                select(ProcessingCheckpointRow)
                .where(ProcessingCheckpointRow.backtest_run_id == run_id.value)
                .order_by(ProcessingCheckpointRow.instrument_id)
            )
        ],
    }
    return _json_checksum(payload)


def _boundary_checksum(
    *,
    orders: tuple[OrderRow, ...],
    fills: tuple[FillRow, ...],
    balances: tuple[PortfolioBalanceRow, ...],
    positions: tuple[PositionRow, ...],
    boundary_timestamp: datetime,
) -> bytes:
    return _json_checksum(
        {
            "boundary": boundary_timestamp,
            "orders": [(str(row.id), row.status) for row in orders],
            "fills": [row.fill_checksum.hex() for row in fills],
            "balances": [
                (
                    row.asset_code,
                    _decimal(row.available_amount),
                    _decimal(row.reserved_amount),
                )
                for row in balances
            ],
            "positions": [
                (
                    str(row.id),
                    row.status,
                    _decimal(row.quantity),
                    row.holding_candle_count,
                    str(row.entry_fill_id),
                    str(row.exit_fill_id),
                )
                for row in positions
            ],
        }
    )


def _json_checksum(payload: object) -> bytes:
    encoded = json.dumps(
        payload,
        default=_json_value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(encoded).digest()


def _json_value(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    if isinstance(value, Decimal):
        return _decimal(value) or "0"
    raise TypeError(f"unsupported checksum value {type(value).__name__}")


def _decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


__all__ = [
    "BacktestRecoveryService",
    "BoundaryConsistencyError",
    "ImmediateBoundaryConsistencyChecker",
    "calculate_run_result_checksum",
    "load_portfolio_snapshot",
]
