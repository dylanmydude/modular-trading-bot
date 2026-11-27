"""Authoritative paper CLOSE/OPEN orchestration over current public REST data."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.application.ports.clock import Clock
from app.application.ports.market_data import MarketDataProvider
from app.backtesting.event_loop import EventLoopRecord, EventLoopStep, EventLoopTrace
from app.backtesting.recovery import recover_risk_state
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.configuration import RiskLimits
from app.domain.models.market_data import InstrumentId
from app.domain.models.state import PaperSessionStatus, ProcessingPhase
from app.domain.value_objects.identifiers import PortfolioId, SessionId
from app.domain.value_objects.time import CandleInterval
from app.execution.simulator import SimulatedExecutionSimulator
from app.indicators.engine import IndicatorEngine
from app.indicators.state import IndicatorSettings
from app.infrastructure.database.mappings.accounting import PositionRow
from app.infrastructure.database.mappings.decisions_execution import FillRow
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.processing import (
    ProcessingCheckpointRecord,
    SqlAlchemyProcessingRepository,
)
from app.infrastructure.repositories.paper_ingestions import (
    PaperCandleIngestionRecord,
    PaperOpenObservationRecord,
    PaperProcessingStatus,
    SqlAlchemyPaperIngestionRepository,
)
from app.infrastructure.repositories.portfolio.unit_of_work import (
    SqlAlchemyPortfolioUnitOfWorkFactory,
)
from app.infrastructure.services.process_backtest_close import (
    CloseDecisionService,
    RiskExitMandatePolicy,
)
from app.infrastructure.services.process_backtest_open import AfterFillHook, DueOpenService
from app.infrastructure.services.reconciliation import ReconciliationService
from app.infrastructure.services.recovery import RecoveryUnsafeError
from app.paper_trading.polling import (
    DEFAULT_PRIMARY_POLL_DELAY,
    PaperBoundaryPoller,
    WaitUntil,
    boundary_schedule,
)
from app.paper_trading.recovery import PaperRecoveryService
from app.paper_trading.session_service import PaperSessionService
from app.risk.manager import RiskManager
from app.strategies.base import VwapMomentumParameters
from app.strategies.vwap_momentum import VwapMomentumStrategy

SafeBoundaryHook = Callable[[datetime], None]


@dataclass(frozen=True, slots=True)
class PaperRunResult:
    """One worker invocation result and its semantic processing trace."""

    session_id: SessionId
    status: PaperSessionStatus
    processed_boundaries: int
    trace: tuple[EventLoopRecord, ...]


class PaperOrchestrator:
    """Reuse the accepted close/open services at real public-data boundaries."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        market_data: MarketDataProvider,
        clock: Clock,
        wait_until: WaitUntil,
        risk_exit_policy: RiskExitMandatePolicy | None = None,
        after_fill_hook: AfterFillHook | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._market_data = market_data
        self._clock = clock
        self._wait_until = wait_until
        self._sessions = PaperSessionService(session_factory)
        self._risk_exit_policy = risk_exit_policy
        self._after_fill_hook = after_fill_hook

    def run(
        self,
        session_id: SessionId,
        *,
        safe_boundary_hook: SafeBoundaryHook | None = None,
        maximum_boundaries: int | None = None,
    ) -> PaperRunResult:
        """Run or restart one explicitly started session from committed phase state."""
        if maximum_boundaries is not None and maximum_boundaries < 1:
            raise ValueError("maximum paper boundaries must be positive")
        record = self._sessions.get(session_id)
        if record.status in {PaperSessionStatus.STOPPED, PaperSessionStatus.PAUSED}:
            return PaperRunResult(session_id, record.status, 0, ())
        if record.status is PaperSessionStatus.CREATED:
            raise RuntimeError("paper session has no authenticated start request")
        configuration = self._sessions.runtime_configuration(session_id)
        indicators = _indicator_engine(configuration)
        try:
            recovery = PaperRecoveryService(self._session_factory).recover(
                session_id=session_id,
                portfolio_id=record.portfolio_id,
                indicator_engine=indicators,
            )
        except RecoveryUnsafeError:
            paused = self._sessions.mark_paused(session_id, paused_at=self._clock.now())
            return PaperRunResult(session_id, paused.status, 0, ())
        if record.status is PaperSessionStatus.STOP_REQUESTED and _safe_to_stop(
            recovery.checkpoints
        ):
            stopped = self._sessions.mark_stopped(
                session_id,
                stopped_at=self._clock.now(),
            )
            return PaperRunResult(session_id, stopped.status, 0, ())
        if record.status is PaperSessionStatus.START_REQUESTED:
            record = self._sessions.mark_running(
                session_id,
                started_at=self._clock.now(),
            )
        if record.status not in {
            PaperSessionStatus.RUNNING,
            PaperSessionStatus.STOP_REQUESTED,
        }:
            raise RuntimeError("paper session is not runnable")

        trace = EventLoopTrace()
        risk_manager = _risk_manager(configuration)
        simulator = SimulatedExecutionSimulator()
        close_service = CloseDecisionService(
            session_factory=self._session_factory,
            configuration=configuration,
            indicator_engine=indicators,
            strategy=_strategy(configuration),
            risk_manager=risk_manager,
            execution_simulator=simulator,
            trace=trace,
            risk_exit_policy=self._risk_exit_policy,
        )
        open_service = DueOpenService(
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
        marks = recovery.mark_prices
        marks.update(self._recover_open_position_marks(record.portfolio_id))
        with self._session_factory() as session:
            risk_state = recover_risk_state(
                session=session,
                portfolio_id=record.portfolio_id,
                started_at=record.started_at or record.created_at,
            )
        instruments = tuple(
            sorted(
                (rule.instrument for rule in configuration.instrument_rules),
                key=str,
            )
        )
        freshness = timedelta(seconds=configuration.effective.data.paper_stale_after_seconds)
        poller = PaperBoundaryPoller(
            market_data=self._market_data,
            clock=self._clock,
            wait_until=self._wait_until,
            freshness_tolerance=freshness,
        )
        processed = 0
        while maximum_boundaries is None or processed < maximum_boundaries:
            current = self._sessions.get(session_id)
            checkpoints = self._checkpoints(session_id)
            if current.status is PaperSessionStatus.STOP_REQUESTED and _safe_to_stop(checkpoints):
                stopped = self._sessions.mark_stopped(
                    session_id,
                    stopped_at=self._clock.now(),
                )
                return PaperRunResult(
                    session_id,
                    stopped.status,
                    processed,
                    trace.records,
                )
            boundary = _next_boundary(checkpoints)
            with self._session_factory() as session:
                ingestions = SqlAlchemyPaperIngestionRepository(session)
                recovered_closes = ingestions.persisted_close_batch(
                    session_id,
                    boundary,
                )
                recovered_opens = ingestions.persisted_open_batch(
                    session_id,
                    boundary,
                )
            close_records: dict[InstrumentId, PaperCandleIngestionRecord] = {
                item.projection.event.instrument: item for item in recovered_closes
            }
            open_records: dict[InstrumentId, PaperOpenObservationRecord] = {
                item.projection.instrument: item for item in recovered_opens
            }
            schedule = boundary_schedule(boundary, freshness_tolerance=freshness)

            def persist_close(
                event: CompletedCandleEvent,
                _fresh: bool,
                records: dict[InstrumentId, PaperCandleIngestionRecord] = close_records,
            ) -> None:
                with self._session_factory() as session, session.begin():
                    records[event.instrument] = SqlAlchemyPaperIngestionRepository(
                        session
                    ).record_close(
                        session_id=session_id,
                        event=event,
                        received_at=self._clock.now(),
                        freshness_tolerance=freshness,
                    )

            def persist_open(
                event: ExecutableOpenEvent,
                _fresh: bool,
                records: dict[InstrumentId, PaperOpenObservationRecord] = open_records,
                deadline: datetime = schedule.freshness_deadline,
            ) -> None:
                if event.instrument in records:
                    return
                with self._session_factory() as session, session.begin():
                    records[event.instrument] = SqlAlchemyPaperIngestionRepository(
                        session
                    ).record_open(
                        session_id=session_id,
                        event=event,
                        freshness_deadline=deadline,
                    )

            def persist_missing(
                instrument: InstrumentId,
                expected_open: datetime,
                phase: str,
            ) -> None:
                with self._session_factory() as session, session.begin():
                    SqlAlchemyPaperIngestionRepository(session).record_missing(
                        session_id=session_id,
                        instrument=instrument,
                        expected_open_time=expected_open,
                        phase=phase,
                        observed_at=self._clock.now(),
                    )

            complete_evidence_recovery = len(close_records) == len(instruments) and len(
                open_records
            ) == len(instruments)
            if not complete_evidence_recovery:
                poller.poll(
                    boundary=boundary,
                    instruments=instruments,
                    on_close=persist_close,
                    on_open=persist_open,
                    on_missing=persist_missing,
                )
            close_eligible = True
            for instrument in instruments:
                ingestion = close_records.get(instrument)
                if ingestion is None:
                    close_eligible = False
                    continue
                if ingestion.processing_status is PaperProcessingStatus.PROCESSED:
                    continue
                if not ingestion.eligible:
                    close_eligible = False
                    continue
                event = ingestion.projection.event
                trace.record(
                    EventLoopStep.CANDLE_CLOSED,
                    boundary,
                    str(instrument),
                )
                trace.record(
                    EventLoopStep.COMPLETED_CANDLE_EMITTED,
                    boundary,
                    str(instrument),
                )
                marks[instrument] = event.close
                result = close_service.process(
                    context_id=session_id,
                    portfolio_id=record.portfolio_id,
                    projection=ingestion.projection,
                    mark_prices=marks,
                    risk_state=risk_state,
                )
                risk_state = result.risk_state
                with self._session_factory() as session, session.begin():
                    SqlAlchemyPaperIngestionRepository(session).mark_processed(
                        ingestion.ingestion_id,
                        processed_at=self._clock.now(),
                    )

            opens_eligible = len(open_records) == len(instruments) and all(
                item.fresh for item in open_records.values()
            )
            if not close_eligible or not opens_eligible:
                current = self._sessions.get(session_id)
                if current.status is PaperSessionStatus.STOP_REQUESTED:
                    return PaperRunResult(
                        session_id,
                        current.status,
                        processed,
                        trace.records,
                    )
                paused = self._sessions.mark_paused(
                    session_id,
                    paused_at=self._clock.now(),
                )
                return PaperRunResult(
                    session_id,
                    paused.status,
                    processed,
                    trace.records,
                )

            trace.record(EventLoopStep.NEXT_OPEN_REACHED, boundary, "portfolio")
            projections = tuple(open_records[item].projection for item in instruments)
            for opening in projections:
                trace.record(
                    EventLoopStep.EXECUTABLE_OPEN_EMITTED,
                    boundary,
                    str(opening.instrument),
                )
                marks[opening.instrument] = opening.executable_reference_open_price
            opened = open_service.process(
                context_id=session_id,
                portfolio_id=record.portfolio_id,
                projections=projections,
                mark_prices=marks,
                risk_state=risk_state,
            )
            risk_state = opened.risk_state
            trace.record(EventLoopStep.FUTURE_FIELDS_HIDDEN, boundary, "portfolio")
            processed += 1
            reconciliation = ReconciliationService(self._session_factory).reconcile(
                portfolio_id=record.portfolio_id.value,
                trigger="BOUNDARY",
                key=f"paper-boundary:{session_id.value}:{boundary.isoformat()}",
            )
            if reconciliation.status != "MATCHED":
                paused = self._sessions.mark_paused(session_id, paused_at=self._clock.now())
                return PaperRunResult(session_id, paused.status, processed, trace.records)
            if safe_boundary_hook is not None:
                safe_boundary_hook(boundary)
            next_poll = (
                boundary + CandleInterval.FIFTEEN_MINUTES.duration + DEFAULT_PRIMARY_POLL_DELAY
            )
            self._sessions.set_poll_after(
                session_id,
                poll_after=next_poll,
                updated_at=self._clock.now(),
            )
        current = self._sessions.get(session_id)
        return PaperRunResult(session_id, current.status, processed, trace.records)

    def _checkpoints(self, session_id: SessionId) -> tuple[ProcessingCheckpointRecord, ...]:
        with self._session_factory() as session:
            return SqlAlchemyProcessingRepository(session).list_checkpoints(session_id)

    def _recover_open_position_marks(
        self, portfolio_id: PortfolioId
    ) -> dict[InstrumentId, Decimal]:
        marks: dict[InstrumentId, Decimal] = {}
        with self._session_factory() as session:
            rows = session.execute(
                select(PositionRow, FillRow, InstrumentRow)
                .join(FillRow, FillRow.id == PositionRow.entry_fill_id)
                .join(InstrumentRow, InstrumentRow.id == PositionRow.instrument_id)
                .where(
                    PositionRow.portfolio_id == portfolio_id.value,
                    PositionRow.status.in_(("OPEN", "EXIT_PENDING")),
                )
            ).all()
            for _position, fill, instrument in rows:
                marks[InstrumentId.parse(instrument.canonical_symbol)] = fill.reference_open_price
        return marks


def _indicator_engine(configuration: object) -> IndicatorEngine:
    from app.infrastructure.repositories.backtesting.configuration import RuntimeConfiguration

    if not isinstance(configuration, RuntimeConfiguration):
        raise TypeError("paper indicators require runtime configuration")
    return IndicatorEngine(
        IndicatorSettings(
            fast_ema_period=configuration.effective.strategy.fast_ema_period,
            slow_ema_period=configuration.effective.strategy.slow_ema_period,
            volume_lookback=configuration.effective.strategy.volume_lookback,
            atr_period=configuration.effective.strategy.atr_period,
            decimal_precision=configuration.effective.decimal_context.precision,
            indicator_scale=configuration.effective.decimal_context.indicator_scale,
        )
    )


def _strategy(configuration: object) -> VwapMomentumStrategy:
    from app.infrastructure.repositories.backtesting.configuration import RuntimeConfiguration

    if not isinstance(configuration, RuntimeConfiguration):
        raise TypeError("paper strategy requires runtime configuration")
    return VwapMomentumStrategy(
        VwapMomentumParameters(
            volume_multiplier=configuration.effective.strategy.volume_multiplier,
            stop_loss_atr_multiple=(configuration.effective.strategy.stop_loss_atr_multiple),
            maximum_holding_candles=(configuration.effective.strategy.maximum_holding_candles),
        )
    )


def _risk_manager(configuration: object) -> RiskManager:
    from app.infrastructure.repositories.backtesting.configuration import RuntimeConfiguration

    if not isinstance(configuration, RuntimeConfiguration):
        raise TypeError("paper risk requires runtime configuration")
    return RiskManager(
        RiskLimits(
            risk_per_trade_rate=configuration.effective.risk.risk_per_trade_rate,
            maximum_notional_rate=(
                configuration.effective.risk.maximum_notional_rate_per_instrument
            ),
            maximum_daily_realised_loss_rate=(
                configuration.effective.risk.maximum_daily_realised_loss_rate
            ),
            consecutive_loss_limit=(configuration.effective.risk.consecutive_losing_trade_limit),
        )
    )


def _next_boundary(checkpoints: tuple[ProcessingCheckpointRecord, ...]) -> datetime:
    if not checkpoints:
        raise RuntimeError("paper session has no processing checkpoints")
    boundaries = {
        (
            item.next_expected_open_time + CandleInterval.FIFTEEN_MINUTES.duration
            if item.current_phase is ProcessingPhase.CLOSE and item.last_completed_boundary is None
            else item.next_expected_open_time
        )
        for item in checkpoints
    }
    if len(boundaries) != 1:
        raise RuntimeError("paper instrument checkpoints do not share one boundary")
    return boundaries.pop()


def _safe_to_stop(checkpoints: tuple[ProcessingCheckpointRecord, ...]) -> bool:
    return bool(checkpoints) and all(
        item.current_phase is ProcessingPhase.CLOSE for item in checkpoints
    )


__all__ = ["PaperOrchestrator", "PaperRunResult", "SafeBoundaryHook"]
