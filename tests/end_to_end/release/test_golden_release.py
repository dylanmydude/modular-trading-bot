"""Versioned, two-instrument release fixture through import, replay, and reports."""

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.ports.clock import Clock
from app.application.ports.market_data_persistence import HistoricalDatasetRecord
from app.application.services.import_market_data import (
    HistoricalImportRequest,
    HistoricalMarketDataImportService,
)
from app.application.services.seal_dataset import HistoricalDatasetSealingService
from app.backtesting.orchestrator import BacktestOrchestrator
from app.backtesting.run_service import BacktestRunService
from app.config.models import DataConfiguration, EffectiveConfiguration, InstrumentRuleReference
from app.config.snapshots import ConfigurationSnapshot
from app.domain.models.configuration import OperatingMode
from app.domain.value_objects.identifiers import JobId
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.market_data.binance.client import (
    BINANCE_PUBLIC_DATA_BASE_URL,
    BinanceMarketDataProvider,
    BinancePublicRestClient,
)
from app.infrastructure.repositories.audit import SqlAlchemyApiAuditRepository
from app.infrastructure.repositories.backtesting.configuration import (
    SqlAlchemyPaperConfigurationRepository,
)
from app.infrastructure.repositories.market_data import SqlAlchemyMarketDataImportUnitOfWorkFactory
from app.infrastructure.repositories.paper_sessions import SqlAlchemyPaperSessionRepository
from app.paper_trading.orchestrator import PaperOrchestrator
from app.reporting.artifacts import LocalReportArtifactStore
from app.reporting.service import BacktestReportingService

ROOT = Path(__file__).parents[2]
GOLDEN = ROOT / "fixtures" / "end_to_end" / "v1_two_instrument_15m.json"
EXPECTED = ROOT / "fixtures" / "end_to_end" / "release_golden_v1_expected.json"
BINANCE = ROOT / "fixtures" / "binance"
START = datetime(2024, 1, 1, tzinfo=UTC)
END = START + timedelta(minutes=39 * 15)
CREATED_AT = datetime(2024, 2, 1, tzinfo=UTC)


class FixedClock:
    """Keep fixture observation timestamps after every completed candle."""

    def now(self) -> datetime:
        return END + timedelta(minutes=1)

    def advance_to(self, event_time: datetime) -> None:
        raise AssertionError(f"fixed release clock cannot advance to {event_time}")


class AdvancingClock:
    """Drive paper polling through the historical fixture's real boundaries."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance_to(self, event_time: datetime) -> None:
        if event_time < self.current:
            raise ValueError("fixture time moved backwards")
        self.current = event_time

    def wait_until(self, event_time: datetime) -> None:
        self.advance_to(event_time)


@pytest.fixture
def release_database() -> Iterator[tuple[Connection, SessionFactory]]:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as connection:
        outer = connection.begin()
        connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        factory: SessionFactory = sessionmaker(
            bind=connection,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield connection, factory
        finally:
            if outer.is_active:
                outer.rollback()
    engine.dispose()


def _provider(clock: Clock | None = None) -> BinanceMarketDataProvider:
    fixture = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert fixture["fixture_version"] == "release-golden-v1"
    assert tuple(sorted(fixture["candles"])) == ("BTCUSDT", "ETHUSDT")

    def handler(request: httpx.Request) -> httpx.Response:
        symbol = request.url.params["symbol"]
        if request.url.path == "/api/v3/exchangeInfo":
            payload = json.loads(
                (BINANCE / f"{symbol.lower()}_exchange_info.json").read_text(encoding="utf-8")
            )
            return httpx.Response(200, request=request, json=payload)
        assert request.url.path == "/api/v3/klines"
        start = int(request.url.params["startTime"])
        end = int(request.url.params["endTime"])
        limit = int(request.url.params["limit"])
        rows = [row for row in fixture["candles"][symbol] if start <= row[0] <= end][:limit]
        return httpx.Response(200, request=request, json=rows)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url=BINANCE_PUBLIC_DATA_BASE_URL,
        timeout=1,
    )
    return BinanceMarketDataProvider(
        client=BinancePublicRestClient(http_client=client, sleeper=lambda _delay: None),
        clock=clock if clock is not None else FixedClock(),
        historical_page_limit=7,
    )


def _import_golden(
    connection: Connection, factory: SessionFactory, key: str
) -> tuple[HistoricalDatasetRecord, tuple[InstrumentRuleReference, ...]]:
    job_id = JobId.new()
    connection.execute(
        text("""INSERT INTO jobs (id, job_type, status, payload, payload_schema_version,
             unique_job_key, priority, available_at, attempts, max_attempts,
             created_at, updated_at) VALUES
             (:id, 'IMPORT_MARKET_DATA', 'QUEUED', '{}'::jsonb, 1,
              :key, 0, :now, 0, 3, :now, :now)"""),
        {"id": job_id.value, "key": key, "now": START},
    )
    unit_factory = SqlAlchemyMarketDataImportUnitOfWorkFactory(factory)
    request = HistoricalImportRequest(
        dataset_key=f"release-golden-v1:{key}",
        requested_start=START,
        requested_end=END,
        job_id=job_id,
    )
    importer = HistoricalMarketDataImportService(
        market_data_provider=_provider(),
        unit_of_work_factory=unit_factory,
        clock=FixedClock(),
    )
    imported = importer.run(request)
    sealing = HistoricalDatasetSealingService(unit_of_work_factory=unit_factory, clock=FixedClock())
    sealed = sealing.seal(imported.dataset_id)
    assert sealed.candle_count == 78
    assert sealed.dataset_checksum is not None
    assert importer.run(request).dataset_id == imported.dataset_id
    assert sealing.seal(imported.dataset_id).dataset_checksum == sealed.dataset_checksum
    rules = tuple(
        InstrumentRuleReference(instrument=row.canonical_symbol, version_id=row.id)
        for row in connection.execute(
            text("""SELECT i.canonical_symbol, r.id FROM instrument_rule_versions r
             JOIN instruments i ON i.id = r.instrument_id
             ORDER BY i.canonical_symbol""")
        )
    )
    assert len(rules) == 2
    return sealed, rules


def _fact_digest(connection: Connection, tables: tuple[str, ...]) -> str:
    """Include full persisted facts, not merely row counts, in replay comparison."""
    facts = tuple(
        (
            table,
            tuple(
                connection.execute(
                    text(f"SELECT row_to_json(t)::text FROM {table} t ORDER BY id")
                ).scalars()
            ),
        )
        for table in tables
    )
    return sha256(repr(facts).encode()).hexdigest()


def test_golden_import_backtest_and_reports_are_repeatable(
    release_database: tuple[Connection, SessionFactory], tmp_path: Path
) -> None:
    connection, factory = release_database
    key = uuid4().hex
    sealed, rules = _import_golden(connection, factory, key)
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
    assert sealed.dataset_checksum is not None
    assert sealed.dataset_checksum.hex() == expected["dataset_checksum"]
    effective = EffectiveConfiguration(
        mode=OperatingMode.BACKTEST,
        data=DataConfiguration(instruments=("BTC/USDT", "ETH/USDT")),
        instrument_rule_versions=rules,
        historical_dataset_id=sealed.dataset_id.value,
    )
    snapshot = ConfigurationSnapshot.create(effective)
    service = BacktestRunService(factory)
    run = service.create(
        run_key=f"release-golden-v1:{key}",
        configuration_snapshot=snapshot,
        opening_quote_balance=Decimal("10000"),
        created_at=START,
    )
    orchestrator = BacktestOrchestrator(session_factory=factory)
    first = orchestrator.run(run.run_id)
    reports = BacktestReportingService(
        session_factory=factory, artifact_store=LocalReportArtifactStore(tmp_path)
    )
    initial_reports = reports.generate_all(run_id=run.run_id, created_at=CREATED_AT)

    tables = (
        "strategy_evaluations",
        "trade_intents",
        "risk_decisions",
        "orders",
        "fills",
        "balance_ledger_entries",
        "positions",
        "portfolio_balances",
        "portfolio_snapshots",
        "processing_event_guards",
        "report_artifacts",
    )
    counts = tuple(
        connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() for table in tables
    )
    fact_digest = _fact_digest(connection, tables)
    fills = tuple(
        tuple(str(value) for value in row)
        for row in connection.execute(
            text("""SELECT i.canonical_symbol, f.side, f.fill_time, f.quantity,
                 f.fill_price, f.fee_amount FROM fills f
                 JOIN instruments i ON i.id = f.instrument_id
                 ORDER BY f.fill_time, f.side DESC, i.canonical_symbol""")
        )
    )
    assert fills == tuple(tuple(item) for item in expected["fills"])
    replay = BacktestOrchestrator(session_factory=factory).run(run.run_id)
    replay_reports = reports.generate_all(
        run_id=run.run_id, created_at=CREATED_AT + timedelta(days=1)
    )
    assert (
        service.create(
            run_key=f"release-golden-v1:{key}",
            configuration_snapshot=snapshot,
            opening_quote_balance=Decimal("10000"),
            created_at=START,
        ).run_id
        == run.run_id
    )
    assert first.result_checksum == replay.result_checksum
    assert snapshot.checksum == service.runtime_configuration(run.configuration_id).checksum
    assert replay.trace == ()
    assert counts == tuple(
        connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() for table in tables
    )
    assert _fact_digest(connection, tables) == fact_digest
    assert tuple(item.content for item in initial_reports) == tuple(
        item.content for item in replay_reports
    )
    assert tuple(item.artifact.content_checksum for item in initial_reports) == tuple(
        item.artifact.content_checksum for item in replay_reports
    )
    assert tuple(item.canonical_report.logical_checksum for item in initial_reports) == tuple(
        item.canonical_report.logical_checksum for item in replay_reports
    )
    assert counts[:6] == tuple(expected["stage_counts"])


def _semantic_facts(
    connection: Connection, context_id: object, portfolio_id: object, kind: str
) -> tuple[tuple[object, ...], ...]:
    """Compare business facts while omitting context IDs and observation metadata."""
    if kind not in {"backtest_run_id", "paper_session_id"}:
        raise ValueError("unsupported context")
    evaluations = tuple(
        connection.execute(
            text(f"""SELECT i.canonical_symbol, e.signal_candle_close_time,
             e.outcome, e.primary_rationale_code, e.rationale_codes,
             e.gate_outcomes, e.indicator_values, e.data_quality_outcome,
             e.position_state, e.pending_workflow_state
             FROM strategy_evaluations e JOIN instruments i ON i.id=e.instrument_id
             WHERE e.{kind}=:id ORDER BY e.signal_candle_close_time,i.canonical_symbol"""),
            {"id": context_id},
        )
    )
    intents = tuple(
        connection.execute(
            text(f"""SELECT i.canonical_symbol, t.signal_candle_close_time,
             t.side, t.intent_type, t.rationale_codes, t.proposed_stop_distance
             FROM trade_intents t JOIN instruments i ON i.id=t.instrument_id
             WHERE t.{kind}=:id ORDER BY t.signal_candle_close_time,i.canonical_symbol"""),
            {"id": context_id},
        )
    )
    orders = tuple(
        connection.execute(
            text(f"""SELECT i.canonical_symbol, o.side, o.due_open_time, o.status,
             o.requested_quantity, o.final_quantity
             FROM orders o JOIN trade_intents t ON t.id=o.trade_intent_id
             JOIN instruments i ON i.id=o.instrument_id
             WHERE t.{kind}=:id ORDER BY o.due_open_time,o.side DESC,i.canonical_symbol"""),
            {"id": context_id},
        )
    )
    fills = tuple(
        connection.execute(
            text(f"""SELECT i.canonical_symbol, f.side, f.fill_time, f.quantity,
             f.fill_price, f.fee_amount FROM fills f
             JOIN orders o ON o.id=f.order_id
             JOIN trade_intents t ON t.id=o.trade_intent_id
             JOIN instruments i ON i.id=f.instrument_id
             WHERE t.{kind}=:id ORDER BY f.fill_time,f.side DESC,i.canonical_symbol"""),
            {"id": context_id},
        )
    )
    risks = tuple(
        connection.execute(
            text(f"""SELECT i.canonical_symbol, t.signal_candle_close_time,
             r.decision_phase, r.decision, r.approved_quantity,
             r.reference_price, r.reason_codes
             FROM risk_decisions r JOIN trade_intents t ON t.id=r.trade_intent_id
             JOIN instruments i ON i.id=t.instrument_id
             WHERE t.{kind}=:id
             ORDER BY t.signal_candle_close_time,r.decision_phase,i.canonical_symbol"""),
            {"id": context_id},
        )
    )
    ledger = tuple(
        connection.execute(
            text("""SELECT asset_code, bucket, entry_type, amount,
             CASE WHEN entry_type='DEPOSIT' THEN NULL ELSE effective_at END
             FROM balance_ledger_entries WHERE portfolio_id=:id
             ORDER BY ledger_sequence"""),
            {"id": portfolio_id},
        )
    )
    balances = tuple(
        connection.execute(
            text("""SELECT asset_code, available_amount, reserved_amount
             FROM portfolio_balances WHERE portfolio_id=:id ORDER BY asset_code"""),
            {"id": portfolio_id},
        )
    )
    positions = tuple(
        connection.execute(
            text("""SELECT i.canonical_symbol, p.opened_quantity, p.quantity,
             p.average_entry_price, p.fixed_stop_price, p.fixed_target_price,
             p.holding_candle_count, p.status, p.realised_pnl
             FROM positions p JOIN instruments i ON i.id=p.instrument_id
             WHERE p.portfolio_id=:id ORDER BY i.canonical_symbol,p.opened_at"""),
            {"id": portfolio_id},
        )
    )
    return evaluations, intents, risks, orders, fills, ledger, balances, positions


def test_golden_paper_and_backtest_share_semantic_results(
    release_database: tuple[Connection, SessionFactory],
) -> None:
    connection, factory = release_database
    key = uuid4().hex
    sealed, rules = _import_golden(connection, factory, key)
    backtest_config = EffectiveConfiguration(
        mode=OperatingMode.BACKTEST,
        instrument_rule_versions=rules,
        historical_dataset_id=sealed.dataset_id.value,
    )
    backtest_run = BacktestRunService(factory).create(
        run_key=f"release-parity-backtest:{key}",
        configuration_snapshot=ConfigurationSnapshot.create(backtest_config),
        opening_quote_balance=Decimal("10000"),
        created_at=START,
    )
    backtest_result = BacktestOrchestrator(session_factory=factory).run(backtest_run.run_id)
    expected = _semantic_facts(
        connection,
        backtest_run.run_id.value,
        backtest_run.portfolio_id.value,
        "backtest_run_id",
    )
    assert len(expected[4]) == 3

    paper_config = EffectiveConfiguration(
        mode=OperatingMode.PAPER,
        instrument_rule_versions=rules,
    )
    with factory() as session, session.begin():
        configuration = SqlAlchemyPaperConfigurationRepository(session).add_or_get(
            ConfigurationSnapshot.create(paper_config),
            created_by_actor="release-parity",
            created_at=START,
        )
        repository = SqlAlchemyPaperSessionRepository(session)
        created = repository.add_or_get(
            session_key=f"release-parity-paper:{key}",
            configuration=configuration,
            opening_quote_balance=Decimal("10000"),
            created_at=START + timedelta(minutes=7),
        )
        audit = SqlAlchemyApiAuditRepository(session).add_success(
            event_type="PAPER_SESSION_START_REQUESTED",
            actor_id="release-parity",
            request_id=uuid4(),
            correlation_id=uuid4(),
            idempotency_key=f"release-parity-paper:{key}",
            target_type="PAPER_SESSION",
            target_id=created.session_id.value,
            request_checksum="c" * 64,
            after_state={"status": "start_requested"},
            occurred_at=START + timedelta(minutes=7),
        )
        started = repository.request_start(
            created.session_id,
            start_audit_event_id=audit.audit_id,
            first_candle_open=START,
            poll_after=START + timedelta(minutes=15, seconds=2),
            requested_at=START + timedelta(minutes=7),
            configuration=configuration,
        )
    clock = AdvancingClock(START + timedelta(minutes=7))
    paper_result = PaperOrchestrator(
        session_factory=factory,
        market_data=_provider(clock),
        clock=clock,
        wait_until=clock.wait_until,
    ).run(started.session_id, maximum_boundaries=38)
    assert paper_result.processed_boundaries == 38
    actual = _semantic_facts(
        connection,
        started.session_id.value,
        started.portfolio_id.value,
        "paper_session_id",
    )
    assert actual == expected
    assert tuple(item.step for item in paper_result.trace) == tuple(
        item.step for item in backtest_result.trace
    )


def test_independent_golden_replay_ignores_global_database_sequences(tmp_path: Path) -> None:
    """Recompute from empty transactional state after PostgreSQL sequences advance."""
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)

    def run_once(report_root: Path) -> tuple[object, ...]:
        with engine.connect() as connection:
            outer = connection.begin()
            connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            factory: SessionFactory = sessionmaker(
                bind=connection,
                class_=Session,
                autoflush=False,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                sealed, rules = _import_golden(connection, factory, "release-independent-v1")
                configuration = ConfigurationSnapshot.create(
                    EffectiveConfiguration(
                        mode=OperatingMode.BACKTEST,
                        instrument_rule_versions=rules,
                        historical_dataset_id=sealed.dataset_id.value,
                    )
                )
                run = BacktestRunService(factory).create(
                    run_key="release-independent-v1",
                    configuration_snapshot=configuration,
                    opening_quote_balance=Decimal("10000"),
                    created_at=START,
                )
                outcome = BacktestOrchestrator(session_factory=factory).run(run.run_id)
                reports = BacktestReportingService(
                    session_factory=factory,
                    artifact_store=LocalReportArtifactStore(report_root),
                ).generate_all(run_id=run.run_id, created_at=CREATED_AT)
                return (
                    configuration.checksum,
                    sealed.dataset_checksum,
                    run.run_id,
                    outcome.result_checksum,
                    tuple(item.canonical_report.logical_checksum for item in reports),
                    tuple(item.artifact.content_checksum for item in reports),
                    tuple(item.content for item in reports),
                    _semantic_facts(
                        connection,
                        run.run_id.value,
                        run.portfolio_id.value,
                        "backtest_run_id",
                    ),
                )
            finally:
                if outer.is_active:
                    outer.rollback()

    try:
        first = run_once(tmp_path / "first")
        second = run_once(tmp_path / "second")
    finally:
        engine.dispose()
    assert first == second
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
    assert expected["stable_run_key"] == "release-independent-v1"
    assert _hex(first[0]) == expected["configuration_checksum"]
    assert _hex(first[1]) == expected["dataset_checksum"]
    assert _hex(first[3]) == expected["run_result_checksum"]
    assert isinstance(first[4], tuple)
    assert {_hex(value) for value in first[4]} == {expected["logical_report_checksum"]}
    assert isinstance(first[5], tuple)
    assert [_hex(value) for value in first[5]] == expected["report_content_checksums"]


def _hex(value: object) -> str:
    assert isinstance(value, bytes)
    return value.hex()
