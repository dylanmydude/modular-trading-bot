"""Shared due-open risk, execution and Phase 10 accounting orchestration."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from uuid import UUID

from app.application.ports.execution import ExecutionOutcome, ExecutionResult
from app.backtesting.event_loop import (
    EventLoopStep,
    EventLoopTrace,
    open_payload_checksum,
    processing_state_checksum,
)
from app.backtesting.recovery import (
    ImmediateBoundaryConsistencyChecker,
    load_portfolio_snapshot,
)
from app.backtesting.replay_cursor import ExecutableOpenProjection
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.intents import (
    IntentStatus,
    RiskDecision,
    RiskDecisionOutcome,
    TradeSide,
)
from app.domain.models.market_data import DataQualityStatus, InstrumentId
from app.domain.models.orders import OrderStatus, SimulatedOrder
from app.domain.models.state import KillSwitchState
from app.domain.value_objects.identifiers import PortfolioId, TradingContextId
from app.execution.simulator import SimulatedExecutionSimulator
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.configuration import (
    RuntimeConfiguration,
)
from app.infrastructure.repositories.backtesting.decisions import (
    SqlAlchemyDecisionRepository,
)
from app.infrastructure.repositories.backtesting.processing import (
    ProcessingGuardRecord,
    ProcessingStatus,
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.kill_switch import SqlAlchemyKillSwitchRepository
from app.infrastructure.repositories.orders import SqlAlchemyOrderRepository
from app.infrastructure.repositories.portfolio.unit_of_work import (
    DueFillApplication,
    SqlAlchemyPortfolioUnitOfWorkFactory,
)
from app.risk.manager import RiskManager
from app.risk.state import RiskState

type AfterFillHook = Callable[[DueFillApplication], None]


@dataclass(frozen=True, slots=True)
class OpenProcessingResult:
    """Committed or replayed open boundary result."""

    duplicate_replay: bool
    risk_state: RiskState
    filled_order_ids: tuple[object, ...]


class DueOpenService:
    """Recheck shared run/session entries and execute exits before entries."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        configuration: RuntimeConfiguration,
        risk_manager: RiskManager,
        execution_simulator: SimulatedExecutionSimulator,
        portfolio_unit_of_work_factory: SqlAlchemyPortfolioUnitOfWorkFactory,
        trace: EventLoopTrace,
        after_fill_hook: AfterFillHook | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._configuration = configuration
        self._risk = risk_manager
        self._execution = execution_simulator
        self._portfolio_units = portfolio_unit_of_work_factory
        self._trace = trace
        self._after_fill_hook = after_fill_hook
        self._consistency = ImmediateBoundaryConsistencyChecker()

    def process(
        self,
        *,
        context_id: TradingContextId,
        portfolio_id: PortfolioId,
        projections: tuple[ExecutableOpenProjection, ...],
        mark_prices: Mapping[InstrumentId, Decimal],
        risk_state: RiskState,
    ) -> OpenProcessingResult:
        if not projections:
            return OpenProcessingResult(False, risk_state, ())
        boundary = projections[0].opening_timestamp
        if any(item.opening_timestamp != boundary for item in projections):
            raise ValueError("open projections must share one boundary")
        events = {
            projection.instrument: projection.to_event(
                observation_timestamp=(projection.observation_timestamp or boundary)
            )
            for projection in projections
        }
        guards = self._acquire_guards(context_id, projections, events)
        duplicate = all(guard.status is ProcessingStatus.COMPLETED for guard in guards)

        with self._session_factory() as session, session.begin():
            due_orders = SqlAlchemyOrderRepository(session).list_due_for_portfolio(
                portfolio_id,
                boundary,
            )
        due_exits = tuple(order for order in due_orders if order.side is TradeSide.SELL)
        due_entries = tuple(order for order in due_orders if order.side is TradeSide.BUY)
        current_risk_state = risk_state
        filled_ids: list[object] = []

        for order in due_exits:
            event = _event_for_order(order, events)
            application = self._execute_and_apply(
                portfolio_id=portfolio_id,
                order=order,
                event=event,
                observation_id=_observation_id(order, guards),
                mark_prices=mark_prices,
                final_risk_decision_id=None,
            )
            if application is not None:
                filled_ids.append(application.fill.order_id)
                current_risk_state = current_risk_state.record_completed_trade(
                    net_realised_result=application.position.realised_profit_and_loss,
                    completed_at=application.fill.filled_at,
                    current_equity=application.snapshot.equity,
                )
        self._trace.record(
            EventLoopStep.DUE_EXITS_EXECUTED,
            boundary,
            "portfolio",
        )

        self._trace.record(
            EventLoopStep.DUE_ENTRY_RISK_RECHECKED,
            boundary,
            "portfolio",
        )
        for order in due_entries:
            event = _event_for_order(order, events)
            final_decision = self._recheck_entry(
                context_id=context_id,
                portfolio_id=portfolio_id,
                order=order,
                event=event,
                mark_prices=mark_prices,
                risk_state=current_risk_state,
            )
            if final_decision.outcome is RiskDecisionOutcome.REJECTED:
                continue
            approved = final_decision.approved_intent
            if approved is None:
                raise RuntimeError("accepted pre-fill decision lacks approved intent")
            executable_order = replace(
                order,
                requested_quantity=approved.approved_quantity,
            )
            application = self._execute_and_apply(
                portfolio_id=portfolio_id,
                order=executable_order,
                event=event,
                observation_id=_observation_id(order, guards),
                mark_prices=mark_prices,
                final_risk_decision_id=final_decision.decision_id,
                persisted_order=order,
            )
            if application is not None:
                filled_ids.append(application.fill.order_id)
        self._trace.record(
            EventLoopStep.DUE_ENTRIES_EXECUTED,
            boundary,
            "portfolio",
        )
        self._trace.record(
            EventLoopStep.FILLS_ACCOUNTING_PERSISTED,
            boundary,
            "portfolio",
        )

        with self._session_factory() as session, session.begin():
            consistency_checksum = self._consistency.check(
                session=session,
                portfolio_id=portfolio_id,
                boundary_timestamp=boundary,
            )
            self._trace.record(
                EventLoopStep.BOUNDARY_CONSISTENCY_VERIFIED,
                boundary,
                "portfolio",
            )
            processing = SqlAlchemyProcessingRepository(session)
            for guard in guards:
                processing.complete_open(
                    guard,
                    state_checksum=processing_state_checksum(
                        consistency_checksum,
                        guard.payload_checksum,
                    ),
                    completed_at=boundary,
                )
            self._trace.record(
                EventLoopStep.OPEN_CHECKPOINT_COMMITTED,
                boundary,
                "portfolio",
            )
        return OpenProcessingResult(
            duplicate_replay=duplicate and not due_orders,
            risk_state=current_risk_state,
            filled_order_ids=tuple(filled_ids),
        )

    def _acquire_guards(
        self,
        context_id: TradingContextId,
        projections: tuple[ExecutableOpenProjection, ...],
        events: Mapping[InstrumentId, ExecutableOpenEvent],
    ) -> tuple[ProcessingGuardRecord, ...]:
        guards: list[ProcessingGuardRecord] = []
        with self._session_factory() as session, session.begin():
            processing = SqlAlchemyProcessingRepository(session)
            for projection in projections:
                event = events[projection.instrument]
                guards.append(
                    processing.acquire_open(
                        context_id=context_id,
                        projection=projection,
                        event=event,
                        payload_checksum=open_payload_checksum(event),
                        acquired_at=event.observation_timestamp,
                    )
                )
        return tuple(guards)

    def _recheck_entry(
        self,
        *,
        context_id: TradingContextId,
        portfolio_id: PortfolioId,
        order: SimulatedOrder,
        event: ExecutableOpenEvent,
        mark_prices: Mapping[InstrumentId, Decimal],
        risk_state: RiskState,
    ) -> RiskDecision:
        with self._session_factory() as session, session.begin():
            decisions = SqlAlchemyDecisionRepository(session)
            initial = decisions.get_risk(order.initial_risk_decision_id)
            portfolio = load_portfolio_snapshot(
                session=session,
                context_id=context_id,
                portfolio_id=portfolio_id,
                configuration_id=self._configuration.configuration_id,
                mark_prices=mark_prices,
                observed_at=event.observation_timestamp,
            )
            exposure = next(
                (
                    value
                    for instrument, value in portfolio.per_instrument_exposure
                    if instrument == order.instrument
                ),
                Decimal(0),
            )
            final = self._risk.recheck_entry(
                initial,
                event,
                portfolio,
                self._configuration.rules_for(order.instrument),
                _kill_switch(session, portfolio_id, event.observation_timestamp),
                risk_state,
                current_instrument_exposure=exposure,
                data_quality_status=DataQualityStatus.FRESH_CONTINUOUS,
            )
            decisions.add_risk(final)
            if final.outcome is RiskDecisionOutcome.REJECTED:
                rejected = replace(
                    order,
                    status=OrderStatus.REJECTED,
                    final_risk_decision_id=final.decision_id,
                    failure_summary=final.rule_codes[0],
                    status_updated_at=event.observation_timestamp,
                )
                SqlAlchemyOrderRepository(session).update_status(rejected)
                decisions.update_intent_status(
                    order.approved_intent_id,
                    status=IntentStatus.REJECTED,
                    updated_at=event.observation_timestamp,
                )
            return final

    def _execute_and_apply(
        self,
        *,
        portfolio_id: PortfolioId,
        order: SimulatedOrder,
        event: ExecutableOpenEvent,
        observation_id: object,
        mark_prices: Mapping[InstrumentId, Decimal],
        final_risk_decision_id: object | None,
        persisted_order: SimulatedOrder | None = None,
    ) -> DueFillApplication | None:
        from uuid import UUID

        from app.domain.value_objects.identifiers import RiskDecisionId

        if not isinstance(observation_id, UUID):
            raise TypeError("open observation identity must be a UUID")
        if final_risk_decision_id is not None and not isinstance(
            final_risk_decision_id,
            RiskDecisionId,
        ):
            raise TypeError("final risk decision identity is invalid")
        result = self._execution.execute_due_order(
            order,
            event,
            self._configuration.execution_assumptions,
            self._configuration.rules_for(order.instrument),
            final_risk_decision_id=final_risk_decision_id,
        )
        if result.outcome is not ExecutionOutcome.FILLED:
            self._persist_terminal_execution(
                result,
                persisted_order=persisted_order or order,
            )
            return None
        if result.fill is None:
            raise RuntimeError("filled execution result lacks its fill")
        completed_order = result.order
        with self._portfolio_units() as unit:
            application = unit.apply_due_fill(
                completed_order=completed_order,
                fill=result.fill,
                executable_open_observation_id=observation_id,
                mark_prices=mark_prices,
            )
        if self._after_fill_hook is not None:
            self._after_fill_hook(application)
        return application

    def _persist_terminal_execution(
        self,
        result: ExecutionResult,
        *,
        persisted_order: SimulatedOrder,
    ) -> None:
        terminal = replace(
            result.order,
            requested_quantity=persisted_order.requested_quantity,
        )
        with self._session_factory() as session, session.begin():
            SqlAlchemyOrderRepository(session).update_status(terminal)
            SqlAlchemyDecisionRepository(session).update_intent_status(
                persisted_order.approved_intent_id,
                status=IntentStatus.REJECTED,
                updated_at=terminal.status_updated_at,
            )


def _event_for_order(
    order: SimulatedOrder,
    events: Mapping[InstrumentId, ExecutableOpenEvent],
) -> ExecutableOpenEvent:
    try:
        return events[order.instrument]
    except KeyError as error:
        raise RuntimeError("due order has no executable open projection") from error


def _observation_id(
    order: SimulatedOrder,
    guards: tuple[ProcessingGuardRecord, ...],
) -> UUID:
    matches = tuple(
        guard.executable_open_observation_id
        for guard in guards
        if guard.instrument == order.instrument
    )
    if len(matches) != 1 or matches[0] is None:
        raise RuntimeError("due order has no unique persisted open observation")
    return matches[0]


def _kill_switch(
    session: object,
    portfolio_id: PortfolioId,
    observed_at: object,
) -> KillSwitchState:
    from datetime import datetime

    from sqlalchemy.orm import Session

    if not isinstance(session, Session) or not isinstance(observed_at, datetime):
        raise TypeError("kill-switch projection requires session and timestamp")
    return SqlAlchemyKillSwitchRepository(session).state(portfolio_id, observed_at=observed_at)


__all__ = [
    "AfterFillHook",
    "BacktestDueOpenService",
    "DueOpenService",
    "OpenProcessingResult",
]


BacktestDueOpenService = DueOpenService
