"""Direct deterministic Phase 11 backtest orchestration."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.backtesting.event_loop import EventLoopRecord, EventLoopStep, EventLoopTrace
from app.backtesting.recovery import (
    BacktestRecoveryService,
    calculate_run_result_checksum,
    recover_risk_state,
)
from app.backtesting.replay_cursor import SealedReplayCursor
from app.backtesting.run_service import BacktestRunService
from app.backtesting.simulated_clock import SimulatedClock
from app.domain.models.configuration import RiskLimits
from app.domain.models.market_data import InstrumentId
from app.domain.models.state import BacktestRunStatus
from app.domain.value_objects.identifiers import RunId
from app.execution.simulator import SimulatedExecutionSimulator
from app.indicators.engine import IndicatorEngine
from app.indicators.state import IndicatorSettings
from app.infrastructure.database.mappings.accounting import PositionRow
from app.infrastructure.database.mappings.decisions_execution import FillRow
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.processing import (
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.backtesting.replay import (
    SqlAlchemySealedReplayRepository,
)
from app.infrastructure.repositories.portfolio.unit_of_work import (
    SqlAlchemyPortfolioUnitOfWorkFactory,
)
from app.infrastructure.services.process_backtest_close import (
    BacktestCloseDecisionService,
    RiskExitMandatePolicy,
)
from app.infrastructure.services.process_backtest_open import (
    AfterFillHook,
    BacktestDueOpenService,
)
from app.infrastructure.services.reconciliation import ReconciliationService
from app.infrastructure.services.recovery import RecoveryCoordinator, RecoveryUnsafeError
from app.risk.manager import RiskManager
from app.risk.state import RiskState
from app.strategies.base import VwapMomentumParameters
from app.strategies.vwap_momentum import VwapMomentumStrategy


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Direct service result without Phase 12 reporting."""

    run_id: RunId
    status: BacktestRunStatus
    result_checksum: bytes
    trace: tuple[EventLoopRecord, ...]


class BacktestOrchestrator:
    """Wire accepted components through the authoritative CLOSE/OPEN sequence."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        risk_exit_policy: RiskExitMandatePolicy | None = None,
        after_fill_hook: AfterFillHook | None = None,
        after_close_hook: Callable[[datetime], None] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._run_service = BacktestRunService(session_factory)
        self._replay_repository = SqlAlchemySealedReplayRepository(session_factory)
        self._risk_exit_policy = risk_exit_policy
        self._after_fill_hook = after_fill_hook
        self._after_close_hook = after_close_hook

    def run(
        self,
        run_id: RunId,
        *,
        safe_boundary_hook: Callable[[datetime], None] | None = None,
    ) -> BacktestResult:
        """Run or resume one existing backtest idempotently to completion."""
        run = self._run_service.get(run_id)
        if run.status is BacktestRunStatus.COMPLETED:
            if run.result_checksum is None:
                raise RuntimeError("completed run lacks result checksum")
            return BacktestResult(
                run_id=run_id,
                status=run.status,
                result_checksum=run.result_checksum,
                trace=(),
            )
        configuration = self._run_service.runtime_configuration(run.configuration_id)
        if configuration.dataset_id is None:
            raise RuntimeError("backtest configuration lacks its sealed dataset")
        dataset = self._replay_repository.require_sealed(configuration.dataset_id)
        resuming = run.status is BacktestRunStatus.RUNNING
        run = self._run_service.start(run_id, started_at=dataset.requested_start)
        if resuming:
            RecoveryCoordinator(self._session_factory).recover(portfolio_id=run.portfolio_id.value)
        trace = EventLoopTrace()
        clock = SimulatedClock(dataset.requested_start)
        cursor = SealedReplayCursor(
            repository=self._replay_repository,
            dataset_id=dataset.dataset_id,
            clock=clock,
        )
        indicator_engine = IndicatorEngine(
            IndicatorSettings(
                fast_ema_period=configuration.effective.strategy.fast_ema_period,
                slow_ema_period=configuration.effective.strategy.slow_ema_period,
                volume_lookback=configuration.effective.strategy.volume_lookback,
                atr_period=configuration.effective.strategy.atr_period,
                decimal_precision=configuration.effective.decimal_context.precision,
                indicator_scale=configuration.effective.decimal_context.indicator_scale,
            )
        )
        strategy = VwapMomentumStrategy(
            VwapMomentumParameters(
                volume_multiplier=configuration.effective.strategy.volume_multiplier,
                stop_loss_atr_multiple=(configuration.effective.strategy.stop_loss_atr_multiple),
                maximum_holding_candles=(configuration.effective.strategy.maximum_holding_candles),
            )
        )
        risk_manager = RiskManager(
            RiskLimits(
                risk_per_trade_rate=configuration.effective.risk.risk_per_trade_rate,
                maximum_notional_rate=(
                    configuration.effective.risk.maximum_notional_rate_per_instrument
                ),
                maximum_daily_realised_loss_rate=(
                    configuration.effective.risk.maximum_daily_realised_loss_rate
                ),
                consecutive_loss_limit=(
                    configuration.effective.risk.consecutive_losing_trade_limit
                ),
            )
        )
        simulator = SimulatedExecutionSimulator()
        with self._session_factory() as session:
            checkpoints = SqlAlchemyProcessingRepository(session).list_checkpoints(run_id)
        marks = BacktestRecoveryService(
            replay_repository=self._replay_repository,
            dataset=dataset,
        ).rebuild_indicators(
            engine=indicator_engine,
            checkpoints=checkpoints,
        )
        marks.update(self._recover_open_position_marks(run.portfolio_id.value))
        risk_state = self._recover_risk_state(
            run_id=run_id,
            portfolio_id=run.portfolio_id.value,
            dataset_start=dataset.requested_start,
        )
        close_service = BacktestCloseDecisionService(
            session_factory=self._session_factory,
            configuration=configuration,
            indicator_engine=indicator_engine,
            strategy=strategy,
            risk_manager=risk_manager,
            execution_simulator=simulator,
            trace=trace,
            risk_exit_policy=self._risk_exit_policy,
        )
        open_service = BacktestDueOpenService(
            session_factory=self._session_factory,
            configuration=configuration,
            risk_manager=risk_manager,
            execution_simulator=simulator,
            portfolio_unit_of_work_factory=SqlAlchemyPortfolioUnitOfWorkFactory(
                self._session_factory
            ),
            trace=trace,
            after_fill_hook=self._after_fill_hook,
        )

        for boundary in cursor.boundaries():
            for close in boundary.completed_closes:
                event = close.event
                trace.record(
                    EventLoopStep.CANDLE_CLOSED,
                    boundary.timestamp,
                    str(event.instrument),
                )
                trace.record(
                    EventLoopStep.COMPLETED_CANDLE_EMITTED,
                    boundary.timestamp,
                    str(event.instrument),
                )
                marks[event.instrument] = event.close
                close_result = close_service.process(
                    context_id=run_id,
                    portfolio_id=run.portfolio_id,
                    projection=close,
                    mark_prices=marks,
                    risk_state=risk_state,
                )
                risk_state = close_result.risk_state

            if self._after_close_hook is not None:
                self._after_close_hook(boundary.timestamp)

            trace.record(
                EventLoopStep.NEXT_OPEN_REACHED,
                boundary.timestamp,
                "portfolio",
            )
            for opening in boundary.executable_opens:
                trace.record(
                    EventLoopStep.EXECUTABLE_OPEN_EMITTED,
                    boundary.timestamp,
                    str(opening.instrument),
                )
                marks[opening.instrument] = opening.executable_reference_open_price
            open_result = open_service.process(
                context_id=run_id,
                portfolio_id=run.portfolio_id,
                projections=boundary.executable_opens,
                mark_prices=marks,
                risk_state=risk_state,
            )
            risk_state = open_result.risk_state
            trace.record(
                EventLoopStep.FUTURE_FIELDS_HIDDEN,
                boundary.timestamp,
                "portfolio",
            )
            if safe_boundary_hook is not None:
                safe_boundary_hook(boundary.timestamp)

        final_reconciliation = ReconciliationService(self._session_factory).reconcile(
            portfolio_id=run.portfolio_id.value,
            trigger="FINAL",
            key=f"backtest-final:{run_id.value}",
        )
        if final_reconciliation.status != "MATCHED":
            raise RecoveryUnsafeError("backtest completion requires a matching reconciliation")
        with self._session_factory() as session:
            result_checksum = calculate_run_result_checksum(session, run_id)
        completed = self._run_service.complete(
            run_id,
            result_checksum=result_checksum,
            completed_at=dataset.requested_end,
        )
        return BacktestResult(
            run_id=run_id,
            status=completed.status,
            result_checksum=result_checksum,
            trace=trace.records,
        )

    def _recover_open_position_marks(self, portfolio_id: object) -> dict[InstrumentId, Decimal]:
        from uuid import UUID

        from app.infrastructure.database.mappings.reference_configuration import (
            InstrumentRow,
        )

        if not isinstance(portfolio_id, UUID):
            raise TypeError("portfolio identity must be a UUID")
        marks: dict[InstrumentId, Decimal] = {}
        with self._session_factory() as session:
            rows = session.execute(
                select(PositionRow, FillRow, InstrumentRow)
                .join(FillRow, FillRow.id == PositionRow.entry_fill_id)
                .join(InstrumentRow, InstrumentRow.id == PositionRow.instrument_id)
                .where(
                    PositionRow.portfolio_id == portfolio_id,
                    PositionRow.status.in_(("OPEN", "EXIT_PENDING")),
                )
            ).all()
            for _position, fill, instrument in rows:
                marks[InstrumentId.parse(instrument.canonical_symbol)] = fill.reference_open_price
        return marks

    def _recover_risk_state(
        self,
        *,
        run_id: RunId,
        portfolio_id: object,
        dataset_start: datetime,
    ) -> RiskState:
        from uuid import UUID

        from app.domain.value_objects.identifiers import PortfolioId

        if not isinstance(portfolio_id, UUID):
            raise TypeError("portfolio identity must be a UUID")
        with self._session_factory() as session:
            return recover_risk_state(
                session=session,
                portfolio_id=PortfolioId(portfolio_id),
                started_at=dataset_start,
            )


__all__ = ["BacktestOrchestrator", "BacktestResult"]
