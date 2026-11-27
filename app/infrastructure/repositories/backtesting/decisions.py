"""Immutable indicator, strategy, intent and risk decision persistence."""

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.backtesting.event_loop import approved_intent_id
from app.domain.models.intents import (
    ApprovedTradeIntent,
    GateOutcome,
    IntentOrigin,
    IntentStatus,
    IntentType,
    ProposedTradeIntent,
    RiskDecision,
    RiskDecisionOutcome,
    RiskDecisionPhase,
    StrategyEvaluation,
    TradeSide,
)
from app.domain.models.market_data import DataQualityStatus, IndicatorSnapshot, InstrumentId
from app.domain.value_objects.identifiers import (
    CandleId,
    ConfigurationId,
    InstrumentRuleVersionId,
    IntentId,
    PortfolioId,
    RiskDecisionId,
    RunId,
    SessionId,
    TradingContextId,
    trading_context_key,
)
from app.infrastructure.database.mappings.decisions_execution import (
    IndicatorSnapshotRow,
    RiskDecisionRow,
    StrategyEvaluationRow,
    TradeIntentRow,
)
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow

INDICATOR_NAMESPACE = UUID("f5d75b26-030f-5dfb-876d-53d601925613")
MANDATED_AUTHORISATION_NAMESPACE = UUID("27e27c6e-b944-583d-8a04-42ea69de5963")


class DecisionPersistenceError(RuntimeError):
    """Raised when immutable decision identity has conflicting facts."""


@dataclass(frozen=True, slots=True)
class PersistedCloseFacts:
    """Identifiers committed for one strategy close evaluation."""

    indicator_snapshot_id: UUID
    evaluation_id: UUID
    intent_id: IntentId | None
    risk_decision_id: RiskDecisionId | None
    order_id: UUID | None


class SqlAlchemyDecisionRepository:
    """Persist and replay deterministic close-boundary decision facts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_indicator(
        self,
        *,
        context_id: TradingContextId | None = None,
        run_id: RunId | None = None,
        configuration_id: ConfigurationId,
        strategy_definition_id: UUID,
        instrument_persistence_id: UUID,
        source_candle_id: CandleId,
        snapshot: IndicatorSnapshot,
        daily_cumulative_volume: Decimal,
        holding_candle_count: int | None,
        data_quality_status: DataQualityStatus,
        state_checksum: bytes,
        created_at: datetime,
    ) -> UUID:
        context = _resolve_context(context_id=context_id, run_id=run_id)
        key = "|".join(
            (
                trading_context_key(context),
                str(configuration_id),
                str(strategy_definition_id),
                str(snapshot.instrument),
                str(source_candle_id),
            )
        )
        identity = uuid_from_key(INDICATOR_NAMESPACE, key)
        calculation_checksum = _checksum(
            {
                "daily_cumulative_volume": daily_cumulative_volume,
                "data_quality": data_quality_status.value,
                "holding_candle_count": holding_candle_count,
                "snapshot": _indicator_values(snapshot),
                "state_checksum": state_checksum.hex(),
            }
        )
        volume_threshold = (
            None
            if snapshot.previous_volume_average_20 is None
            else snapshot.previous_volume_average_20 * Decimal("1.5")
        )
        values = {
            "id": identity,
            **_context_values(context),
            "configuration_snapshot_id": configuration_id.value,
            "strategy_definition_id": strategy_definition_id,
            "instrument_id": instrument_persistence_id,
            "source_candle_id": source_candle_id.value,
            "daily_vwap": snapshot.daily_vwap,
            "daily_cumulative_volume": daily_cumulative_volume,
            "ema_9": snapshot.ema_9,
            "ema_21": snapshot.ema_21,
            "previous_ema_9": snapshot.previous_ema_9,
            "previous_ema_21": snapshot.previous_ema_21,
            "previous_20_volume_average": snapshot.previous_volume_average_20,
            "volume_threshold": volume_threshold,
            "atr_14": snapshot.atr_14,
            "holding_candle_count": holding_candle_count,
            "warmup_status": "READY" if snapshot.ready else "WARMING_UP",
            "data_quality_status": _database_quality(data_quality_status),
            "calculation_checksum": calculation_checksum,
            "created_at": created_at,
        }
        self._session.execute(
            insert(IndicatorSnapshotRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.get(IndicatorSnapshotRow, identity)
        if row is None or row.calculation_checksum != calculation_checksum:
            raise DecisionPersistenceError("indicator snapshot identity conflicts")
        return identity

    def add_evaluation(
        self,
        *,
        evaluation: StrategyEvaluation,
        strategy_definition_id: UUID,
        instrument_persistence_id: UUID,
        source_candle_id: CandleId,
        indicator_snapshot_id: UUID,
        position_state: str,
        pending_workflow_state: str,
    ) -> UUID:
        checksum = _checksum(
            {
                "data_quality": evaluation.data_quality_status.value,
                "gates": [_gate_value(gate) for gate in evaluation.gate_outcomes],
                "indicator_values": _indicator_values_from_evaluation(evaluation),
                "instrument": str(evaluation.instrument),
                "outcome": evaluation.outcome.value,
                "primary": evaluation.primary_rationale_code.value,
                "rationales": [code.value for code in evaluation.rationale_codes],
                "signal_close": evaluation.signal_candle_timestamp,
            }
        )
        values = {
            "id": evaluation.evaluation_id.value,
            **_context_values(evaluation.context_id),
            "configuration_snapshot_id": evaluation.configuration_id.value,
            "strategy_definition_id": strategy_definition_id,
            "instrument_id": instrument_persistence_id,
            "source_candle_id": source_candle_id.value,
            "indicator_snapshot_id": indicator_snapshot_id,
            "signal_candle_close_time": evaluation.signal_candle_timestamp,
            "outcome": evaluation.outcome.value.upper(),
            "primary_rationale_code": evaluation.primary_rationale_code.value,
            "rationale_codes": [code.value for code in evaluation.rationale_codes],
            "gate_outcomes": {
                gate.gate: {
                    "status": gate.status.value,
                    "operands": {
                        name: _json_scalar(value) for name, value in gate.operands
                    },
                }
                for gate in evaluation.gate_outcomes
            },
            "indicator_values": _indicator_values_from_evaluation(evaluation),
            "data_quality_outcome": _database_quality(
                evaluation.data_quality_status
            ),
            "position_state": position_state,
            "pending_workflow_state": pending_workflow_state,
            "evaluation_checksum": checksum,
            "created_at": evaluation.created_at,
        }
        self._session.execute(
            insert(StrategyEvaluationRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.get(StrategyEvaluationRow, evaluation.evaluation_id.value)
        if row is None or row.evaluation_checksum != checksum:
            raise DecisionPersistenceError("strategy evaluation identity conflicts")
        return row.id

    def add_intent(
        self,
        *,
        intent: ProposedTradeIntent,
        strategy_definition_id: UUID,
        instrument_persistence_id: UUID,
        source_candle_id: CandleId,
        strategy_evaluation_id: UUID | None,
        status: IntentStatus,
    ) -> ProposedTradeIntent:
        proposal_checksum = _checksum(
            {
                "configuration_id": str(intent.configuration_id),
                "context_id": str(intent.context_id),
                "data_quality": intent.data_quality_status.value,
                "indicators": _indicator_values(intent.indicators),
                "instrument": str(intent.instrument),
                "intent_type": intent.intent_type.value,
                "maximum_holding": intent.proposed_maximum_holding_candles,
                "origin": intent.origin.value,
                "rationales": [code.value for code in intent.rationale_codes],
                "side": intent.side.value,
                "signal": _signal_values(intent),
                "signal_close": intent.signal_candle_timestamp,
                "stop_distance": intent.proposed_stop_distance,
                "strategy_name": intent.strategy_name,
                "strategy_version": intent.strategy_version,
            }
        )
        entry = intent.intent_type is IntentType.ENTRY_LONG
        values = {
            "id": intent.intent_id.value,
            "strategy_evaluation_id": strategy_evaluation_id,
            "origin": "STRATEGY" if intent.origin is IntentOrigin.STRATEGY else "RISK",
            **_context_values(intent.context_id),
            "configuration_snapshot_id": intent.configuration_id.value,
            "strategy_definition_id": strategy_definition_id,
            "instrument_id": instrument_persistence_id,
            "signal_candle_id": source_candle_id.value,
            "signal_candle_close_time": intent.signal_candle_timestamp,
            "side": intent.side.value.upper(),
            "intent_type": intent.intent_type.value.upper(),
            "rationale_codes": [code.value for code in intent.rationale_codes],
            "indicator_values": _indicator_values(intent.indicators),
            "previous_indicator_values": {
                "previous_ema_9": _json_scalar(intent.indicators.previous_ema_9),
                "previous_ema_21": _json_scalar(intent.indicators.previous_ema_21),
            },
            "signal_ohlcv": _signal_values(intent),
            "data_quality_status": _database_quality(intent.data_quality_status),
            "proposed_stop_distance": (
                intent.proposed_stop_distance if entry else None
            ),
            "proposed_maximum_holding_candles": (
                intent.proposed_maximum_holding_candles if entry else None
            ),
            "advisory_quantity": None,
            "current_status": status.value.upper(),
            "superseded_by_intent_id": None,
            "status_updated_at": intent.created_at,
            "created_at": intent.created_at,
            "proposal_checksum": proposal_checksum,
        }
        self._session.execute(
            insert(TradeIntentRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.get(TradeIntentRow, intent.intent_id.value)
        if row is None or row.proposal_checksum != proposal_checksum:
            raise DecisionPersistenceError("trade intent identity conflicts")
        return intent

    def add_risk(self, decision: RiskDecision) -> RiskDecision:
        approved = decision.approved_intent
        approved_identity = (
            None
            if approved is None
            else approved_intent_id(
                proposed_intent_id=decision.proposed_intent_id,
                decision_checksum=decision.decision_checksum,
            )
        )
        sizing = dict(decision.sizing_quantities)
        candidate = sizing.get("unrounded_quantity")
        original_candidate = (
            candidate if candidate is not None and candidate > Decimal(0) else None
        )
        database_approved_quantity = (
            approved.approved_quantity
            if approved is not None
            and decision.outcome
            in {RiskDecisionOutcome.APPROVED, RiskDecisionOutcome.RESIZED}
            else None
        )
        rule_outcomes: dict[str, object] = {
            "approved_intent_id": (
                None if approved_identity is None else str(approved_identity)
            ),
            "approved_quantity": (
                None if approved is None else _decimal_text(approved.approved_quantity)
            ),
            "available_quote_balance": _decimal_text(
                decision.available_quote_balance
            ),
            "fee_rate": _decimal_text(decision.fee_rate),
            "rule_facts": list(decision.rule_facts),
            "sizing_quantities": [
                (name, _decimal_text(value))
                for name, value in decision.sizing_quantities
            ],
        }
        values = {
            "id": decision.decision_id.value,
            "trade_intent_id": decision.proposed_intent_id.value,
            "configuration_snapshot_id": decision.configuration_id.value,
            "portfolio_id": decision.portfolio_id.value,
            "decision_phase": decision.phase.value.upper(),
            "decision": decision.outcome.value.upper(),
            "approved_quantity": database_approved_quantity,
            "original_candidate_quantity": original_candidate,
            "reference_price": decision.reference_price,
            "stop_distance": decision.stop_distance,
            "portfolio_equity": decision.current_equity,
            "start_of_day_equity": decision.start_of_day_equity,
            "daily_realised_pnl": decision.daily_realised_profit_and_loss,
            "current_exposure": decision.current_instrument_exposure,
            "consecutive_losing_trades": (
                decision.consecutive_losing_completed_trades
            ),
            "reason_codes": list(decision.rule_codes),
            "rule_outcomes": rule_outcomes,
            "instrument_rule_version_id": (
                decision.instrument_rule_version_id.value
            ),
            "decision_checksum": decision.decision_checksum,
            "created_at": decision.decided_at,
        }
        self._session.execute(
            insert(RiskDecisionRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.get(RiskDecisionRow, decision.decision_id.value)
        if row is None or row.decision_checksum != decision.decision_checksum:
            raise DecisionPersistenceError("risk decision identity conflicts")
        return decision

    def get_risk(self, decision_id: RiskDecisionId) -> RiskDecision:
        row = self._session.get(RiskDecisionRow, decision_id.value)
        if row is None:
            raise DecisionPersistenceError("risk decision does not exist")
        intent = self._session.get(TradeIntentRow, row.trade_intent_id)
        if intent is None:
            raise DecisionPersistenceError("risk decision intent does not exist")
        instrument_row = self._session.get(InstrumentRow, intent.instrument_id)
        if instrument_row is None:
            raise DecisionPersistenceError("risk decision instrument does not exist")
        outcome = RiskDecisionOutcome(row.decision.lower())
        approved_quantity_text = row.rule_outcomes.get("approved_quantity")
        approved_quantity = (
            row.approved_quantity
            if row.approved_quantity is not None
            else (
                None
                if not isinstance(approved_quantity_text, str)
                else Decimal(approved_quantity_text)
            )
        )
        approved = (
            None
            if approved_quantity is None
            else ApprovedTradeIntent(
                proposed_intent_id=IntentId(row.trade_intent_id),
                instrument=InstrumentId.parse(instrument_row.canonical_symbol),
                side=TradeSide(intent.side.lower()),
                approved_quantity=approved_quantity,
                configuration_id=ConfigurationId(row.configuration_snapshot_id),
                approved_at=row.created_at,
            )
        )
        raw_sizing = row.rule_outcomes.get("sizing_quantities", [])
        raw_facts = row.rule_outcomes.get("rule_facts", [])
        return RiskDecision(
            decision_id=RiskDecisionId(row.id),
            proposed_intent_id=IntentId(row.trade_intent_id),
            portfolio_id=PortfolioId(row.portfolio_id),
            phase=RiskDecisionPhase(row.decision_phase.lower()),
            outcome=outcome,
            rule_codes=tuple(row.reason_codes),
            approved_intent=approved,
            configuration_id=ConfigurationId(row.configuration_snapshot_id),
            instrument_rule_version_id=InstrumentRuleVersionId(
                row.instrument_rule_version_id
            ),
            reference_price=_required_decimal(row.reference_price, "reference price"),
            stop_distance=Decimal(0) if row.stop_distance is None else row.stop_distance,
            current_equity=row.portfolio_equity,
            available_quote_balance=Decimal(
                str(row.rule_outcomes.get("available_quote_balance", "0"))
            ),
            start_of_day_equity=row.start_of_day_equity,
            daily_realised_profit_and_loss=row.daily_realised_pnl,
            current_instrument_exposure=row.current_exposure,
            consecutive_losing_completed_trades=row.consecutive_losing_trades,
            fee_rate=Decimal(str(row.rule_outcomes.get("fee_rate", "0"))),
            sizing_quantities=_decimal_pairs(raw_sizing),
            rule_facts=_string_pairs(raw_facts),
            decision_checksum=row.decision_checksum,
            decided_at=row.created_at,
        )

    def add_mandated_execution_authorisation(
        self,
        decision: RiskDecision,
    ) -> RiskDecisionId:
        """Persist schema-required INITIAL approval after a mandated-exit fact."""
        if (
            decision.phase is not RiskDecisionPhase.MANDATED_EXIT
            or decision.outcome is not RiskDecisionOutcome.EXIT_REQUIRED
            or decision.approved_intent is None
        ):
            raise DecisionPersistenceError(
                "mandated execution authorisation requires EXIT_REQUIRED"
            )
        checksum = sha256(
            b"mandated-exit-execution-authorisation-v1\x1f"
            + decision.decision_checksum
        ).digest()
        identity = RiskDecisionId.from_stable_key(
            MANDATED_AUTHORISATION_NAMESPACE,
            checksum.hex(),
        )
        values = {
            "id": identity.value,
            "trade_intent_id": decision.proposed_intent_id.value,
            "configuration_snapshot_id": decision.configuration_id.value,
            "portfolio_id": decision.portfolio_id.value,
            "decision_phase": "INITIAL",
            "decision": "APPROVED",
            "approved_quantity": decision.approved_intent.approved_quantity,
            "original_candidate_quantity": decision.approved_intent.approved_quantity,
            "reference_price": decision.reference_price,
            "stop_distance": decision.stop_distance,
            "portfolio_equity": decision.current_equity,
            "start_of_day_equity": decision.start_of_day_equity,
            "daily_realised_pnl": decision.daily_realised_profit_and_loss,
            "current_exposure": decision.current_instrument_exposure,
            "consecutive_losing_trades": (
                decision.consecutive_losing_completed_trades
            ),
            "reason_codes": ["RISK_EXIT_MANDATED", "RISK_APPROVE_EXIT"],
            "rule_outcomes": {
                "approved_intent_id": str(
                    approved_intent_id(
                        proposed_intent_id=decision.proposed_intent_id,
                        decision_checksum=checksum,
                    )
                ),
                "approved_quantity": _decimal_text(
                    decision.approved_intent.approved_quantity
                ),
                "available_quote_balance": _decimal_text(
                    decision.available_quote_balance
                ),
                "fee_rate": _decimal_text(decision.fee_rate),
                "mandated_risk_decision_id": str(decision.decision_id),
                "rule_facts": list(decision.rule_facts),
                "sizing_quantities": [
                    ["exit_quantity", _decimal_text(
                        decision.approved_intent.approved_quantity
                    )]
                ],
            },
            "instrument_rule_version_id": (
                decision.instrument_rule_version_id.value
            ),
            "decision_checksum": checksum,
            "created_at": decision.decided_at,
        }
        self._session.execute(
            insert(RiskDecisionRow).values(**values).on_conflict_do_nothing()
        )
        row = self._session.get(RiskDecisionRow, identity.value)
        if row is None or row.decision_checksum != checksum:
            raise DecisionPersistenceError(
                "mandated execution authorisation identity conflicts"
            )
        return identity

    def update_intent_status(
        self,
        intent_id: IntentId,
        *,
        status: IntentStatus,
        updated_at: datetime,
    ) -> None:
        row = self._session.scalar(
            select(TradeIntentRow)
            .where(TradeIntentRow.id == intent_id.value)
            .with_for_update()
        )
        if row is None:
            raise DecisionPersistenceError("trade intent does not exist")
        current = IntentStatus(row.current_status.lower())
        if current is status:
            return
        allowed = {
            IntentStatus.PROPOSED: {IntentStatus.APPROVED, IntentStatus.REJECTED},
            IntentStatus.APPROVED: {IntentStatus.REJECTED, IntentStatus.EXECUTED},
        }
        if status not in allowed.get(current, set()):
            raise DecisionPersistenceError(
                f"intent cannot transition from {current.value} to {status.value}"
            )
        row.current_status = status.value.upper()
        row.status_updated_at = updated_at
        self._session.flush()


def uuid_from_key(namespace: UUID, key: str) -> UUID:
    from uuid import uuid5

    return uuid5(namespace, key)


def _resolve_context(
    *,
    context_id: TradingContextId | None,
    run_id: RunId | None,
) -> TradingContextId:
    if context_id is not None and run_id is not None:
        raise ValueError("provide context_id or legacy run_id, not both")
    resolved = context_id if context_id is not None else run_id
    if not isinstance(resolved, RunId | SessionId):
        raise TypeError("decision persistence requires a RunId or SessionId")
    return resolved


def _context_values(context_id: TradingContextId) -> dict[str, UUID | None]:
    if isinstance(context_id, RunId):
        return {"backtest_run_id": context_id.value, "paper_session_id": None}
    return {"backtest_run_id": None, "paper_session_id": context_id.value}


def _database_quality(status: DataQualityStatus) -> str:
    if status is DataQualityStatus.FRESH_CONTINUOUS:
        return "VALID"
    if status is DataQualityStatus.WARMING_UP:
        return "INCOMPLETE"
    return status.value.upper()


def _indicator_values(snapshot: IndicatorSnapshot) -> dict[str, object]:
    return {
        "atr_14": _json_scalar(snapshot.atr_14),
        "continuous": snapshot.continuous,
        "daily_vwap": _json_scalar(snapshot.daily_vwap),
        "ema_21": _json_scalar(snapshot.ema_21),
        "ema_9": _json_scalar(snapshot.ema_9),
        "previous_20_volume_average": _json_scalar(
            snapshot.previous_volume_average_20
        ),
        "previous_ema_21": _json_scalar(snapshot.previous_ema_21),
        "previous_ema_9": _json_scalar(snapshot.previous_ema_9),
        "ready": snapshot.ready,
        "signal_candle_open_timestamp": _json_scalar(
            snapshot.signal_candle_open_timestamp
        ),
    }


def _indicator_values_from_evaluation(
    evaluation: StrategyEvaluation,
) -> dict[str, object]:
    if evaluation.proposed_intents:
        return _indicator_values(evaluation.proposed_intents[0].indicators)
    values: dict[str, object] = {}
    for gate in evaluation.gate_outcomes:
        for name, value in gate.operands:
            if name in {
                "atr_14",
                "daily_vwap",
                "ema_9",
                "ema_21",
                "previous_ema_9",
                "previous_ema_21",
                "previous_average",
            }:
                values[name] = _json_scalar(value)
    return values


def _gate_value(gate: GateOutcome) -> dict[str, object]:
    return {
        "gate": gate.gate,
        "status": gate.status.value,
        "operands": [(name, _json_scalar(value)) for name, value in gate.operands],
    }


def _signal_values(intent: ProposedTradeIntent) -> dict[str, object]:
    candle = intent.signal_candle
    return {
        "close": _decimal_text(candle.close),
        "high": _decimal_text(candle.high),
        "low": _decimal_text(candle.low),
        "open": _decimal_text(candle.open),
        "open_timestamp": candle.open_timestamp.isoformat(),
        "volume": _decimal_text(candle.volume),
    }


def _checksum(value: object) -> bytes:
    encoded = json.dumps(
        value,
        default=_json_scalar,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(encoded).digest()


def _json_scalar(value: object) -> object:
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    return value


def _decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _required_decimal(value: Decimal | None, name: str) -> Decimal:
    if value is None:
        raise DecisionPersistenceError(f"risk decision {name} is missing")
    return value


def _decimal_pairs(value: object) -> tuple[tuple[str, Decimal], ...]:
    if not isinstance(value, list):
        return ()
    pairs: list[tuple[str, Decimal]] = []
    for item in value:
        if isinstance(item, list | tuple) and len(item) == 2:
            pairs.append((str(item[0]), Decimal(str(item[1]))))
    return tuple(pairs)


def _string_pairs(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        return ()
    pairs: list[tuple[str, str]] = []
    for item in value:
        if isinstance(item, list | tuple) and len(item) == 2:
            pairs.append((str(item[0]), str(item[1])))
    return tuple(pairs)


__all__ = [
    "DecisionPersistenceError",
    "PersistedCloseFacts",
    "SqlAlchemyDecisionRepository",
]
