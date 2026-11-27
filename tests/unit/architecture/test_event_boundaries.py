"""Static and runtime tests for close/open event separation."""

import subprocess
import sys
from pathlib import Path
from typing import get_type_hints

from app.application.ports.execution import ExecutionSimulator
from app.application.ports.indicators import IndicatorEngine
from app.application.ports.market_data import MarketDataProvider
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent


def test_port_annotations_are_not_ambiguous() -> None:
    """Indicators, execution and market data expose distinct event types."""
    indicator_hints = get_type_hints(IndicatorEngine.update)
    execution_hints = get_type_hints(ExecutionSimulator.execute_due_order)
    close_hints = get_type_hints(MarketDataProvider.get_completed_candle_event)
    open_hints = get_type_hints(MarketDataProvider.observe_executable_open)

    assert indicator_hints["event"] is CompletedCandleEvent
    assert execution_hints["executable_open"] is ExecutableOpenEvent
    assert close_hints["return"] == CompletedCandleEvent | None
    assert open_hints["return"] == ExecutableOpenEvent | None


def test_mypy_rejects_close_open_substitution(tmp_path: Path) -> None:
    """Static checking rejects both directions of accidental event substitution."""
    invalid_program = tmp_path / "invalid_event_substitution.py"
    invalid_program.write_text(
        """
from app.application.ports.execution import ExecutionSimulator
from app.application.ports.indicators import IndicatorEngine
from app.domain.events.completed_candle import CompletedCandleEvent
from app.domain.events.executable_open import ExecutableOpenEvent
from app.domain.models.configuration import ExecutionAssumptions
from app.domain.models.market_data import InstrumentRules
from app.domain.models.orders import SimulatedOrder

def wrong_indicator(engine: IndicatorEngine, event: ExecutableOpenEvent) -> None:
    engine.update(event)

def wrong_execution(
    simulator: ExecutionSimulator,
    order: SimulatedOrder,
    event: CompletedCandleEvent,
    assumptions: ExecutionAssumptions,
    rules: InstrumentRules,
) -> None:
    simulator.execute_due_order(order, event, assumptions, rules)
""".strip(),
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-error-summary",
            "--cache-dir=/tmp/phase2-mypy-test-cache",
            str(invalid_program),
        ],
        cwd=Path.cwd(),
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert result.stdout.count("incompatible type") == 2
    assert 'expected "CompletedCandleEvent"' in result.stdout
    assert 'expected "ExecutableOpenEvent"' in result.stdout
