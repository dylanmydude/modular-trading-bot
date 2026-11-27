"""Tests for framework-independent domain dependency direction."""

import ast
import sys
from pathlib import Path


def test_domain_imports_only_standard_library_and_domain_modules() -> None:
    """The domain cannot depend on Pydantic, FastAPI, SQLAlchemy or adapters."""
    violations: list[str] = []
    for path in Path("app/domain").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            module: str | None = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", maxsplit=1)[0]
                    if root not in sys.stdlib_module_names:
                        violations.append(f"{path}: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module
                if module is None or module.startswith("app.domain"):
                    continue
                root = module.split(".", maxsplit=1)[0]
                if root not in sys.stdlib_module_names:
                    violations.append(f"{path}: {module}")

    assert violations == []
