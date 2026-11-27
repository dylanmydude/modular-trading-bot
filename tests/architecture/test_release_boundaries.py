"""Executable release scan for V1 dependency and non-live boundaries."""

import ast
import sys
import tomllib
from pathlib import Path

from app.config.models import DataConfiguration, ExecutionConfiguration, StrategyConfiguration
from app.domain.models.configuration import OperatingMode
from app.infrastructure.market_data.binance.client import (
    _ALLOWED_PUBLIC_PATHS,
    BINANCE_PUBLIC_DATA_BASE_URL,
)
from app.infrastructure.services.process_backtest_close import (
    BacktestCloseDecisionService,
    CloseDecisionService,
)
from app.infrastructure.services.process_backtest_open import (
    BacktestDueOpenService,
    DueOpenService,
)

ROOT = Path(__file__).parents[2]


def _imports(path: Path) -> tuple[str, ...]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.append(node.module)
    return tuple(names)


def test_domain_and_application_dependency_direction() -> None:
    violations: list[str] = []
    for path in (ROOT / "app" / "domain").rglob("*.py"):
        for name in _imports(path):
            if (
                name.startswith("app.domain")
                or name.split(".", maxsplit=1)[0] in sys.stdlib_module_names
            ):
                continue
            violations.append(f"{path.relative_to(ROOT)}: {name}")
    for path in (ROOT / "app" / "application").rglob("*.py"):
        for name in _imports(path):
            if name.startswith(("app.infrastructure", "fastapi", "sqlalchemy", "psycopg", "httpx")):
                violations.append(f"{path.relative_to(ROOT)}: {name}")
    assert violations == []


def test_public_adapter_has_no_external_order_or_account_surface() -> None:
    adapter = ROOT / "app" / "infrastructure" / "market_data" / "binance" / "client.py"
    tree = ast.parse(adapter.read_text(encoding="utf-8"))
    calls = tuple(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    )
    assert not any(
        isinstance(node.func, ast.Attribute)
        and node.func.attr in {"post", "put", "patch", "delete"}
        for node in calls
    )
    assert frozenset({"/api/v3/klines", "/api/v3/exchangeInfo"}) == _ALLOWED_PUBLIC_PATHS
    assert BINANCE_PUBLIC_DATA_BASE_URL == "https://data-api.binance.vision"
    assert not any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(
            part in node.value.lower() for part in ("api-key", "secretkey", "/account", "/order")
        )
        for node in ast.walk(tree)
    )


def test_v1_has_only_approved_modes_strategy_instruments_and_execution() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert dockerfile.startswith("FROM python:3.12.")
    assert "image: postgres:16." in compose
    assert set(OperatingMode) == {OperatingMode.BACKTEST, OperatingMode.PAPER}
    assert StrategyConfiguration().strategy_class == "VwapMomentumStrategy"
    assert {path.name for path in (ROOT / "app" / "strategies").glob("*.py")} == {
        "__init__.py",
        "base.py",
        "decision_context.py",
        "rationale_codes.py",
        "vwap_momentum.py",
    }
    assert DataConfiguration().instruments == ("BTC/USDT", "ETH/USDT")
    execution = ExecutionConfiguration()
    assert execution.order_type == "simulated_market"
    assert execution.complete_fills_only
    assert not execution.partial_fills_enabled
    assert not execution.limit_orders_enabled


def test_backtest_and_paper_use_the_same_core_service_classes() -> None:
    assert BacktestCloseDecisionService is CloseDecisionService
    assert BacktestDueOpenService is DueOpenService
    modules = (
        ROOT / "app" / "backtesting" / "orchestrator.py",
        ROOT / "app" / "paper_trading" / "orchestrator.py",
    )
    shared = {
        "IndicatorEngine",
        "VwapMomentumStrategy",
        "RiskManager",
        "SimulatedExecutionSimulator",
        "SqlAlchemyPortfolioUnitOfWorkFactory",
    }
    for path in modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        called = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert shared <= called


def test_no_forbidden_queue_streaming_dependency_or_float_literal() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = (
        *project["project"]["dependencies"],
        *project["project"]["optional-dependencies"]["dev"],
    )
    forbidden = {"redis", "celery", "kafka", "rabbitmq", "websockets", "websocket-client"}
    trading_dirs = {
        "domain",
        "config",
        "risk",
        "execution",
        "portfolio",
        "strategies",
        "indicators",
        "backtesting",
    }
    assert not any(
        item.split("[", maxsplit=1)[0].split("=", maxsplit=1)[0].lower() in forbidden
        for item in dependencies
    )
    violations: list[str] = []
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for name in _imports(path):
            if name.split(".", maxsplit=1)[0] in forbidden:
                violations.append(f"{path.relative_to(ROOT)}: {name}")
        for node in ast.walk(tree):
            if path.relative_to(ROOT / "app").parts[0] not in trading_dirs:
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, float):
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: float literal")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: float conversion")
    assert violations == []
