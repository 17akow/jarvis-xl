"""Enforces the Database Manager as the sole storage-engine touch point
(DATABASE.md §2/§17), at the import level — the same structural guarantee the
provider-SDK boundary test gives. ``aiosqlite`` (and the stdlib ``sqlite3``
driver) may be imported in exactly ONE file: ``backend/managers/database.py``.
Everything else — the conversation store, the Memory Manager — goes through
the Database Manager's async query API and never touches the engine, so the
deliberate SQLite-vs-PostgreSQL choice stays swappable behind this one file.
"""

from __future__ import annotations

import ast
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"

# Storage-engine driver -> the one file allowed to import it.
_ALLOWED: dict[str, Path] = {
    "aiosqlite": BACKEND_ROOT / "managers" / "database.py",
    "sqlite3": BACKEND_ROOT / "managers" / "database.py",
}


def _imported_roots(source: str) -> set[str]:
    tree = ast.parse(source)
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_storage_engine_is_imported_only_inside_the_database_manager() -> None:
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        imported = _imported_roots(path.read_text())
        for driver, allowed_file in _ALLOWED.items():
            if driver in imported and path != allowed_file:
                offenders.append(f"{path.relative_to(BACKEND_ROOT.parent)} imports {driver!r}")

    assert offenders == [], (
        "The storage engine must be reached ONLY through the Database Manager "
        f"(DATABASE.md §2/§17). Offending imports: {offenders}"
    )


def test_the_database_manager_actually_imports_its_driver() -> None:
    """Guard the test above against passing vacuously if database.py stopped
    importing aiosqlite.
    """
    imported = _imported_roots(_ALLOWED["aiosqlite"].read_text())
    assert "aiosqlite" in imported
