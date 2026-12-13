"""Shared harness for Phase 4 knowledge tests — a real Database Manager +
Knowledge Manager over a temp dir, with a real audit log. Mirrors
``tests/fixtures/memory_harness.py``: the vector-store side defaults to the
hermetic ``FakeVectorStore`` (no model download, no qdrant) so the mechanics
suite stays fast and network-free; the real, model-backed ``VectorStore`` is
used only in the dedicated semantic-quality tests.

Registering a vault as a workspace is the CALLER's job — monkeypatch
``backend.security.workspaces.PROJECT_REGISTRY`` the same way
``tests/unit/test_terminal_tool.py`` does. ``resolve_workspace()`` is the
only workspace lookup the Knowledge Manager uses; there is no second,
knowledge-specific registry to keep in sync.

Excluded from mypy --strict like the rest of tests/fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tests.fixtures.vector_store_fake import FakeVectorStore

from backend.core.interfaces import IVectorStore
from backend.managers.database import DatabaseManager
from backend.managers.knowledge_manager import KnowledgeManager
from backend.security.audit import AuditLog


@dataclass
class KnowledgeStack:
    db: DatabaseManager
    knowledge: KnowledgeManager
    db_path: Path
    audit_path: Path
    vectors: IVectorStore

    async def close(self) -> None:
        await self.db.shutdown()


async def open_stack(tmp_path: Path, *, vector_store: IVectorStore | None = None) -> KnowledgeStack:
    db_path = tmp_path / "jarvis.db"
    audit_path = tmp_path / "audit.log"
    db = DatabaseManager(db_path)
    await db.initialize()
    vectors = vector_store if vector_store is not None else FakeVectorStore()
    knowledge = KnowledgeManager(db, vectors, AuditLog(audit_path))
    await knowledge.initialize()
    return KnowledgeStack(
        db=db, knowledge=knowledge, db_path=db_path, audit_path=audit_path, vectors=vectors
    )


def write_note(vault_root: Path, rel_path: str, content: str) -> Path:
    """Write a markdown note at ``rel_path`` inside ``vault_root``, creating
    parent directories as needed. Returns the absolute path written.
    """
    path = vault_root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path
