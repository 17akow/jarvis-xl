"""Shared harness for Phase 3/3B memory tests — a real Database Manager +
Memory Manager + SQLite conversation store over a temp dir, with a real audit
log. Nothing mocked below the SQL engine boundary. The vector-store side
defaults to the hermetic ``FakeVectorStore`` (no model download, no qdrant) —
this keeps the whole Phase 3 test suite fast and network-free while still
exercising the REAL two-store write/read code paths in the Memory Manager.
The real, model-backed ``VectorStore`` is used ONLY in the dedicated
semantic-quality tests (``tests/unit/test_semantic_recall.py``) that need to
prove actual meaning-based matching, not just the mechanics.

Excluded from mypy --strict like the rest of tests/fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tests.fixtures.vector_store_fake import FakeVectorStore

from backend.core.interfaces import IVectorStore, Provenance
from backend.managers.database import DatabaseManager
from backend.managers.memory_manager import MemoryManager
from backend.memory.persistent import SqliteConversationMemory
from backend.security.audit import AuditLog


@dataclass
class MemoryStack:
    db: DatabaseManager
    memory: MemoryManager
    conversation: SqliteConversationMemory
    db_path: Path
    audit_path: Path
    vectors: IVectorStore

    async def close(self) -> None:
        await self.db.shutdown()


async def open_stack(tmp_path: Path, *, vector_store: IVectorStore | None = None) -> MemoryStack:
    db_path = tmp_path / "jarvis.db"
    audit_path = tmp_path / "audit.log"
    db = DatabaseManager(db_path)
    await db.initialize()
    vectors = vector_store if vector_store is not None else FakeVectorStore()
    memory = MemoryManager(db, vectors, AuditLog(audit_path))
    await memory.initialize()
    conversation = SqliteConversationMemory(db)
    return MemoryStack(
        db=db,
        memory=memory,
        conversation=conversation,
        db_path=db_path,
        audit_path=audit_path,
        vectors=vectors,
    )


def provenance(**overrides: str) -> Provenance:
    """A complete provenance, overridable per field."""
    base = {
        "source_type": "user_statement",
        "source_ref": "session-1",
        "created_by": "tool:remember_fact",
        "supporting_text": "the owner said so",
    }
    base.update(overrides)
    return Provenance(**base)  # type: ignore[arg-type]
