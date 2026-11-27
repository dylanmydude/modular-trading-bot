"""Phase 9 dependency and feature-boundary tests."""

import ast
from pathlib import Path

from app.domain.models.orders import OrderType


def test_execution_has_no_network_or_binance_dependency() -> None:
    execution_root = Path("app/execution")
    imported_modules: set[str] = set()
    for source_path in execution_root.glob("*.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_modules.add(node.module)

    forbidden = {"httpx", "requests", "socket", "websockets"}
    assert not any(module.split(".")[0] in forbidden for module in imported_modules)
    assert not any("binance" in module.lower() for module in imported_modules)


def test_version_one_exposes_market_orders_only() -> None:
    assert tuple(OrderType) == (OrderType.MARKET,)
