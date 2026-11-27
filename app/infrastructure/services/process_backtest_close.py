"""Authoritative completed-candle decision transaction for runs and sessions."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

from sqlalchemy import select

from app.backtesting.event_loop import (
    EventLoopStep,
    EventLoopTrace,
    approved_intent_id,
    close_payload_checksum,
    processing_state_checksum,
)
from app.backtesting.recovery import load_portfolio_snapshot
from app.backtesting.replay_cursor import CompletedCloseProjection
from app.domain.models.intents import (
    EntryRiskEstimate,
    IntentStatus,
    IntentType,
    RiskDecision,
    RiskDecisionOutcome,
)
from app.domain.models.market_data import DataQualityStatus, InstrumentId
from app.domain.models.portfolio import PortfolioSnapshot, Position
from app.domain.models.state import KillSwitchState
from app.domain.models.strategy import DecisionDataQuality, StrategyDecisionContext
from app.domain.value_objects.identifiers import PortfolioId, TradingContextId
from app.execution.pricing import calculate_execution_price
from app.execution.simulator import SimulatedExecutionSimulator
from app.indicators.engine import IndicatorEngine
from app.infrastructure.database.mappings.decisions_execution import OrderRow
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.application_events import (
    SqlAlchemyApplicationEventRepository,
)
from app.infrastructure.repositories.backtesting.configuration import (
    RuntimeConfiguration,
)
from app.infrastructure.repositories.backtesting.decisions import (
    SqlAlchemyDecisionRepository,
)
from app.infrastructure.repositories.backtesting.processing import (
    ProcessingStatus,
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.kill_switch import SqlAlchemyKillSwitchRepository
from app.infrastructure.repositories.orders import SqlAlchemyOrderRepository
from app.infrastructure.repositories.portfolio.positions import SqlAlchemyPositionRepository
from app.risk.manager import RiskManager
from app.risk.state import RiskState
from app.strategies.vwap_momentum import VwapMomentumStrategy

type RiskExitMandatePolicy = Callable[[StrategyDecisionContext, PortfolioSnapshot], bool]


@dataclass(frozen=True, slots=True)
class CloseProcessingResult:
    """Committed close outcome and volatile risk state for the next boundary."""

    duplicate_replay: bool
    risk_state: RiskState
    scheduled_order_id: object | None


class CloseDecisionService:
    """Process shared run/session continuity and decisions in documented order."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        configuration: RuntimeConfiguration,
        indicator_engine: IndicatorEngine,
        strategy: VwapMomentumStrategy,
        risk_manager: RiskManager,
        execution_simulator: SimulatedExecutionSimulator,
        trace: EventLoopTrace,
        risk_exit_policy: RiskExitMandatePolicy | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._configuration = configuration
        self._indicators = indicator_engine
        self._strategy = strategy
        self._risk = risk_manager
        self._execution = execution_simulator
        self._trace = trace
        self._risk_exit_policy = risk_exit_policy or (lambda _context, _portfolio: False)

    def process(
        self,
        *,
        context_id: TradingContextId,
        portfolio_id: PortfolioId,
        projection: CompletedCloseProjection,
        mark_prices: Mapping[InstrumentId, Decimal],
        risk_state: RiskState,
    ) -> CloseProcessingResult:
        event = projection.event
        payload_checksum = close_payload_checksum(
            candle_id=projection.candle_id,
            event=event,
        )
        with self._session_factory() as session, session.begin():
            guard = SqlAlchemyProcessingRepository(session).acquire_close(
                context_id=context_id,
                projection=projection,
                payload_checksum=payload_checksum,
                acquired_at=event.close_timestamp,
            )
            if guard.status is ProcessingStatus.COMPLETED:
                return CloseProcessingResult(True, risk_state, None)

        self._trace.record(
            EventLoopStep.CONTINUITY_VALIDATED,
            event.close_timestamp,
            str(event.instrument),
        )
        snapshot = self._indicators.update(event)
        self._trace.record(
            EventLoopStep.INDICATORS_UPDATED,
            event.close_timestamp,
            str(event.instrument),
        )
        state = self._indicators.state(event.instrument)
        if state is None:
            raise RuntimeError("indicator update did not create recoverable state")

        with self._session_factory() as session, session.begin():
            processing = SqlAlchemyProcessingRepository(session)
            guard = processing.acquire_close(
                context_id=context_id,
                projection=projection,
                payload_checksum=payload_checksum,
                acquired_at=event.close_timestamp,
            )
            if guard.status is ProcessingStatus.COMPLETED:
                return CloseProcessingResult(True, risk_state, None)
            positions = SqlAlchemyPositionRepository(session)
            active = positions.get_active(
                portfolio_id=portfolio_id,
                instrument_id=projection.instrument_persistence_id,
                for_update=True,
            )
            if active is not None and event.open_timestamp >= active.opened_at:
                active = positions.increment_holding(
                    position_id=active.position_id,
                    event=event,
                    recorded_at=event.close_timestamp,
                )
            self._trace.record(
                EventLoopStep.HOLDING_CANDLE_COUNTED,
                event.close_timestamp,
                str(event.instrument),
            )
            pending_entry, pending_exit = _pending_workflow(
                session,
                portfolio_id=portfolio_id,
                instrument_persistence_id=projection.instrument_persistence_id,
            )
            portfolio = load_portfolio_snapshot(
                session=session,
                context_id=context_id,
                portfolio_id=portfolio_id,
                configuration_id=self._configuration.configuration_id,
                mark_prices=mark_prices,
                observed_at=event.close_timestamp,
            )
            current_risk_state = risk_state.at_boundary(
                boundary_at=event.close_timestamp,
                current_equity=portfolio.equity,
            )
            kill_switch = _kill_switch_state(
                session,
                portfolio_id=portfolio_id,
                observed_at=event.close_timestamp,
            )
            quality_status = _quality_status(snapshot)
            context = StrategyDecisionContext(
                context_id=context_id,
                configuration_id=self._configuration.configuration_id,
                candle_event=event,
                indicators=snapshot,
                data_quality=DecisionDataQuality(
                    status=quality_status,
                    fresh=True,
                    continuous=snapshot.continuous,
                    chronological=True,
                    new_candle=True,
                    current_session_complete=snapshot.daily_vwap is not None,
                    warmed_up=snapshot.ready,
                ),
                open_position=active,
                pending_entry_exists=pending_entry,
                pending_exit_exists=pending_exit,
                kill_switch_status=kill_switch.status,
                evaluated_at=event.close_timestamp,
            )

            mandated: RiskDecision | None = None
            mandated_intent = None
            if (
                active is not None
                and not pending_exit
                and self._risk_exit_policy(context, portfolio)
            ):
                mandated_exit = self._risk.mandate_exit(
                    context,
                    portfolio,
                    event.close,
                    self._configuration.rules_for(event.instrument),
                    kill_switch,
                    current_risk_state,
                    maximum_holding_candles=(
                        self._configuration.effective.strategy.maximum_holding_candles
                    ),
                )
                mandated_intent = mandated_exit.intent
                mandated = mandated_exit.decision
                context = replace(context, pending_exit_exists=True)
            self._trace.record(
                EventLoopStep.RISK_EXITS_EVALUATED,
                event.close_timestamp,
                str(event.instrument),
            )

            evaluation = self._strategy.evaluate(context)
            self._trace.record(
                EventLoopStep.ORDINARY_EXITS_EVALUATED,
                event.close_timestamp,
                str(event.instrument),
            )
            self._trace.record(
                EventLoopStep.ENTRIES_EVALUATED,
                event.close_timestamp,
                str(event.instrument),
            )
            decisions = SqlAlchemyDecisionRepository(session)
            indicator_id = decisions.add_indicator(
                context_id=context_id,
                configuration_id=self._configuration.configuration_id,
                strategy_definition_id=self._configuration.strategy_definition_id,
                instrument_persistence_id=projection.instrument_persistence_id,
                source_candle_id=projection.candle_id,
                snapshot=snapshot,
                daily_cumulative_volume=state.vwap.cumulative_volume,
                holding_candle_count=(None if active is None else active.completed_holding_candles),
                data_quality_status=quality_status,
                state_checksum=state.checksum(),
                created_at=event.close_timestamp,
            )
            evaluation_id = decisions.add_evaluation(
                evaluation=evaluation,
                strategy_definition_id=self._configuration.strategy_definition_id,
                instrument_persistence_id=projection.instrument_persistence_id,
                source_candle_id=projection.candle_id,
                indicator_snapshot_id=indicator_id,
                position_state="POSITION_OPEN" if active is not None else "FLAT",
                pending_workflow_state=(
                    "EXIT_PENDING"
                    if pending_exit or mandated_intent is not None
                    else "ENTRY_PENDING"
                    if pending_entry
                    else "NONE"
                ),
            )

            intent = (
                mandated_intent
                if mandated_intent is not None
                else (evaluation.proposed_intents[0] if evaluation.proposed_intents else None)
            )
            decision = mandated
            scheduled_order_id: object | None = None
            if intent is not None:
                decisions.add_intent(
                    intent=intent,
                    strategy_definition_id=self._configuration.strategy_definition_id,
                    instrument_persistence_id=projection.instrument_persistence_id,
                    source_candle_id=projection.candle_id,
                    strategy_evaluation_id=(None if mandated_intent is not None else evaluation_id),
                    status=IntentStatus.PROPOSED,
                )
                if decision is None:
                    decision = self._assess_initial(
                        intent=intent,
                        portfolio=portfolio,
                        position=active,
                        pending_entry=pending_entry,
                        quality_status=quality_status,
                        kill_switch=kill_switch,
                        risk_state=current_risk_state,
                    )
                decisions.add_risk(decision)
                accepted = decision.outcome in {
                    RiskDecisionOutcome.APPROVED,
                    RiskDecisionOutcome.RESIZED,
                    RiskDecisionOutcome.EXIT_REQUIRED,
                }
                decisions.update_intent_status(
                    intent.intent_id,
                    status=(IntentStatus.APPROVED if accepted else IntentStatus.REJECTED),
                    updated_at=event.close_timestamp,
                )
                if accepted:
                    approved = decision.approved_intent
                    if approved is None:
                        raise RuntimeError("accepted risk decision lacks approved intent")
                    initial_risk_id = (
                        decisions.add_mandated_execution_authorisation(decision)
                        if decision.outcome is RiskDecisionOutcome.EXIT_REQUIRED
                        else decision.decision_id
                    )
                    order = self._execution.schedule_order(
                        approved,
                        initial_risk_decision_id=initial_risk_id,
                        portfolio_id=portfolio_id,
                        signal_close_timestamp=event.close_timestamp,
                        interval=event.interval,
                        assumptions=self._configuration.execution_assumptions,
                    )
                    order = SqlAlchemyOrderRepository(session).add_or_get(order)
                    scheduled_order_id = order.order_id
                    approved_id = approved_intent_id(
                        proposed_intent_id=intent.intent_id,
                        decision_checksum=decision.decision_checksum,
                    )
                    SqlAlchemyApplicationEventRepository(session).add_or_get(
                        event_type="TRADE_INTENT_APPROVED",
                        aggregate_type="APPROVED_INTENT",
                        aggregate_id=approved_id.value,
                        aggregate_version=1,
                        context_id=context_id,
                        configuration_id=self._configuration.configuration_id,
                        correlation_id=intent.correlation_id.value,
                        causation_id=decision.decision_id.value,
                        payload={
                            "intent_id": str(intent.intent_id),
                            "order_id": str(order.order_id),
                            "quantity": format(approved.approved_quantity, "f"),
                        },
                        occurred_at=event.close_timestamp,
                    )

            state_checksum = processing_state_checksum(
                payload_checksum,
                state.checksum(),
                portfolio.snapshot_checksum or b"",
                str(evaluation.evaluation_id),
                "none" if decision is None else str(decision.decision_id),
                "none" if scheduled_order_id is None else str(scheduled_order_id),
            )
            processing.complete_close(
                guard,
                state_checksum=state_checksum,
                completed_at=event.close_timestamp,
            )
            self._trace.record(
                EventLoopStep.CLOSE_FACTS_PERSISTED,
                event.close_timestamp,
                str(event.instrument),
            )
            return CloseProcessingResult(
                duplicate_replay=False,
                risk_state=current_risk_state,
                scheduled_order_id=scheduled_order_id,
            )

    def _assess_initial(
        self,
        *,
        intent: object,
        portfolio: PortfolioSnapshot,
        position: Position | None,
        pending_entry: bool,
        quality_status: DataQualityStatus,
        kill_switch: KillSwitchState,
        risk_state: RiskState,
    ) -> RiskDecision:
        from app.domain.models.intents import ProposedTradeIntent

        if not isinstance(intent, ProposedTradeIntent):
            raise TypeError("risk assessment requires a proposed trade intent")
        rules = self._configuration.rules_for(intent.instrument)
        if intent.intent_type is IntentType.EXIT_LONG:
            return self._risk.assess_exit(
                intent,
                portfolio,
                intent.signal_candle.close,
                rules,
                kill_switch,
                risk_state,
                decided_at=intent.signal_candle.close_timestamp,
            )
        if intent.proposed_stop_distance is None:
            stop_distance = Decimal(0)
        else:
            stop_distance = intent.proposed_stop_distance
        estimated = calculate_execution_price(
            reference_price=intent.signal_candle.close,
            side=intent.side,
            assumptions=self._configuration.execution_assumptions,
            price_tick=rules.price_tick,
        ).fill_price
        available = next(
            (
                balance.available
                for balance in portfolio.balances
                if balance.asset == intent.instrument.quote_asset
            ),
            Decimal(0),
        )
        exposure = next(
            (
                value
                for instrument, value in portfolio.per_instrument_exposure
                if instrument == intent.instrument
            ),
            Decimal(0),
        )
        return self._risk.assess(
            intent,
            portfolio,
            EntryRiskEstimate(
                current_equity=portfolio.equity,
                available_quote_balance=available,
                stop_distance=stop_distance,
                estimated_buy_fill_price=estimated,
                fee_rate=self._configuration.execution_assumptions.fee_rate,
                current_instrument_exposure=exposure,
                pending_entry_exists=pending_entry,
                data_quality_status=quality_status,
                scaling_in_requested=position is not None,
            ),
            rules,
            kill_switch,
            risk_state,
        )


def _pending_workflow(
    session: object,
    *,
    portfolio_id: PortfolioId,
    instrument_persistence_id: object,
) -> tuple[bool, bool]:
    from sqlalchemy.orm import Session

    if not isinstance(session, Session):
        raise TypeError("pending workflow requires a database session")
    rows = tuple(
        session.scalars(
            select(OrderRow).where(
                OrderRow.portfolio_id == portfolio_id.value,
                OrderRow.instrument_id == instrument_persistence_id,
                OrderRow.status.in_(("PENDING", "DUE")),
            )
        )
    )
    return (
        any(row.side == "BUY" for row in rows),
        any(row.side == "SELL" for row in rows),
    )


def _kill_switch_state(
    session: object,
    *,
    portfolio_id: PortfolioId,
    observed_at: object,
) -> KillSwitchState:
    from datetime import datetime

    from sqlalchemy.orm import Session

    if not isinstance(session, Session) or not isinstance(observed_at, datetime):
        raise TypeError("kill-switch projection requires session and timestamp")
    return SqlAlchemyKillSwitchRepository(session).state(portfolio_id, observed_at=observed_at)


def _quality_status(snapshot: object) -> DataQualityStatus:
    from app.domain.models.market_data import IndicatorSnapshot

    if not isinstance(snapshot, IndicatorSnapshot):
        raise TypeError("quality derivation requires an indicator snapshot")
    if not snapshot.continuous:
        return DataQualityStatus.GAP
    if not snapshot.ready:
        return DataQualityStatus.WARMING_UP
    return DataQualityStatus.FRESH_CONTINUOUS


__all__ = [
    "BacktestCloseDecisionService",
    "CloseDecisionService",
    "CloseProcessingResult",
    "RiskExitMandatePolicy",
]


BacktestCloseDecisionService = CloseDecisionService
