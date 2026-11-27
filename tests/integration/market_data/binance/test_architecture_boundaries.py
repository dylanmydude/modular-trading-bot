"""Static safety tests for the Phase 4 adapter boundary."""

import ast
from pathlib import Path

BINANCE_PACKAGE = Path(__file__).parents[4] / "app" / "infrastructure" / "market_data" / "binance"


def test_adapter_does_not_import_database_or_trading_subsystems() -> None:
    forbidden_prefixes = (
        "app.infrastructure.database",
        "app.execution",
        "app.indicators",
        "app.portfolio",
        "app.risk",
        "app.strategies",
    )

    for path in BINANCE_PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported = [
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        ]
        assert not any(
            name.startswith(prefix) for name in imported for prefix in forbidden_prefixes
        ), path.name


def test_adapter_contains_no_non_get_http_call_or_float_conversion() -> None:
    source = "\n".join(path.read_text(encoding="utf-8") for path in BINANCE_PACKAGE.glob("*.py"))

    for forbidden in (".post(", ".put(", ".patch(", ".delete(", "float("):
        assert forbidden not in source
