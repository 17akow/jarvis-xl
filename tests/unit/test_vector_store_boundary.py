"""Enforces the Vector Store as the sole vector-engine/embedding-model touch
point (Phase 3B), at the import level — mirroring
``tests/unit/test_database_boundary.py`` (the SQL boundary) and
``tests/unit/test_provider_boundary.py`` (the LLM-SDK boundary). ``qdrant_client``
and ``fastembed`` may be imported in exactly ONE file:
``backend/managers/vector_store.py``. Everything else — the Memory Manager,
the memory tools, the agent — goes through the generic ``IVectorStore``
interface and never touches the vector engine or the embedding model
directly, so the deliberate Qdrant-embedded + local-fastembed choice stays
swappable behind this one file.
"""

from __future__ import annotations

import ast
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"

# Vector-engine / embedding-model SDK -> the one file allowed to import it.
_ALLOWED: dict[str, Path] = {
    "qdrant_client": BACKEND_ROOT / "managers" / "vector_store.py",
    "fastembed": BACKEND_ROOT / "managers" / "vector_store.py",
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


def test_vector_engine_is_imported_only_inside_the_vector_store() -> None:
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        imported = _imported_roots(path.read_text())
        for sdk_root, allowed_file in _ALLOWED.items():
            if sdk_root in imported and path != allowed_file:
                offenders.append(f"{path.relative_to(BACKEND_ROOT.parent)} imports {sdk_root!r}")

    assert offenders == [], (
        "The vector engine and embedding model must be reached ONLY through "
        f"the Vector Store. Offending imports: {offenders}"
    )


def test_the_vector_store_actually_imports_its_sdks() -> None:
    """Guard the test above against passing vacuously if vector_store.py
    stopped importing qdrant_client/fastembed.
    """
    for sdk_root, allowed_file in _ALLOWED.items():
        imported = _imported_roots(allowed_file.read_text())
        assert sdk_root in imported, f"{allowed_file} no longer imports {sdk_root!r}"


def test_both_real_and_fake_vector_stores_satisfy_the_interface() -> None:
    """Structural, no-model-load check: both the real (Qdrant-backed)
    VectorStore and the test-only FakeVectorStore are genuine IVectorStore
    subclasses implementing every abstract method — mirrors
    TestBothConcreteProvidersSatisfyTheContract for ILLMProvider.
    """
    from tests.fixtures.vector_store_fake import FakeVectorStore

    from backend.core.interfaces import IVectorStore
    from backend.managers.vector_store import VectorStore

    assert isinstance(FakeVectorStore(), IVectorStore)
    # VectorStore's __init__ takes paths but does no I/O until initialize();
    # constructing it here (no model load, no client open) is enough to
    # prove it's a complete IVectorStore implementation.
    import tempfile
    from pathlib import Path as _Path

    tmp = _Path(tempfile.mkdtemp())
    assert isinstance(VectorStore(tmp / "q", tmp / "m"), IVectorStore)
