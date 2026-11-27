"""Application use cases depend on ports and core types, not database adapters."""

import ast
from pathlib import Path


def test_application_services_do_not_import_infrastructure_or_sqlalchemy() -> None:
    violations: list[str] = []
    for path in Path("app/application/services").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: tuple[str, ...] = ()
            if isinstance(node, ast.Import):
                names = tuple(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                names = (node.module,)
            for name in names:
                if name.startswith(("app.infrastructure", "sqlalchemy", "psycopg")):
                    assert isinstance(node, (ast.Import, ast.ImportFrom))
                    violations.append(f"{path}:{node.lineno}: {name}")
    assert violations == []
