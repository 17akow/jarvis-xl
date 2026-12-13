"""The Knowledge Manager is the ONLY knowledge write arbiter
(KNOWLEDGE_SYSTEM.md §14/§27) — enforced structurally AND behaviourally,
mirroring ``tests/unit/test_write_arbiter.py`` for facts.

Structural: no module other than the Knowledge Manager authors a write to
``knowledge_documents``/``knowledge_chunks``. Behavioural: the knowledge
tools hold only an ``IKnowledge``, never a database connection, and cannot
write those tables directly.
"""

from __future__ import annotations

import re
from pathlib import Path

from backend.core.interfaces import (
    IKnowledge,
    IndexResult,
    KnowledgeChunk,
    NoteWriteMode,
    NoteWriteResult,
)
from backend.tools.knowledge import IndexKnowledgeTool, SearchKnowledgeTool

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"
KNOWLEDGE_MANAGER = BACKEND_ROOT / "managers" / "knowledge_manager.py"

# Row-level writes to the knowledge tables (CREATE TABLE in migrations is not
# a row write and is excluded).
_KNOWLEDGE_WRITE = re.compile(
    r"(insert\s+into\s+knowledge_(documents|chunks)"
    r"|update\s+knowledge_(documents|chunks)"
    r"|delete\s+from\s+knowledge_(documents|chunks))",
    re.I,
)


def test_only_the_knowledge_manager_writes_the_knowledge_tables() -> None:
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        if path == KNOWLEDGE_MANAGER:
            continue
        if _KNOWLEDGE_WRITE.search(path.read_text()):
            offenders.append(str(path.relative_to(BACKEND_ROOT.parent)))
    assert offenders == [], (
        "Only the Knowledge Manager may write knowledge_documents/knowledge_chunks "
        f"(write arbiter). Offending modules: {offenders}"
    )


def test_the_knowledge_manager_actually_writes_the_knowledge_tables() -> None:
    """Guard against the scan above passing vacuously."""
    assert _KNOWLEDGE_WRITE.search(KNOWLEDGE_MANAGER.read_text())


class _SpyKnowledge(IKnowledge):
    """Records calls; a tool must reach knowledge ONLY through this API."""

    def __init__(self) -> None:
        self.index_vault_calls: list[str] = []
        self.index_document_calls: list[tuple[str, str]] = []
        self.search_calls: list[tuple[str, str | None]] = []
        self.write_note_calls: list[tuple[str, str, str, NoteWriteMode]] = []
        self.linked_chunks_calls: list[tuple[str, str]] = []

    async def index_vault(self, vault_name: str) -> IndexResult:
        self.index_vault_calls.append(vault_name)
        return IndexResult(
            vault_name=vault_name,
            documents_scanned=0,
            documents_indexed=0,
            documents_unchanged=0,
            documents_deleted=0,
            chunks_written=0,
        )

    async def index_document(self, vault_name: str, doc_path: str) -> IndexResult:
        self.index_document_calls.append((vault_name, doc_path))
        return IndexResult(
            vault_name=vault_name,
            documents_scanned=1,
            documents_indexed=1,
            documents_unchanged=0,
            documents_deleted=0,
            chunks_written=1,
        )

    async def search(
        self, query: str, *, vault_name: str | None = None, limit: int = 5
    ) -> list[KnowledgeChunk]:
        self.search_calls.append((query, vault_name))
        return []

    async def linked_chunks(
        self, vault_name: str, doc_path: str, *, limit: int = 4
    ) -> list[KnowledgeChunk]:
        self.linked_chunks_calls.append((vault_name, doc_path))
        return []

    async def write_note(
        self,
        vault_name: str,
        doc_path: str,
        content: str,
        *,
        mode: NoteWriteMode = NoteWriteMode.CREATE,
    ) -> NoteWriteResult:
        self.write_note_calls.append((vault_name, doc_path, content, mode))
        return NoteWriteResult(
            vault_name=vault_name,
            doc_path=doc_path,
            mode=mode,
            created=True,
            bytes_written=len(content.encode("utf-8")),
            chunks_indexed=1,
        )


class TestToolsGoThroughTheArbiter:
    async def test_index_tool_delegates_to_the_knowledge_manager(self) -> None:
        spy = _SpyKnowledge()
        tool = IndexKnowledgeTool(spy)

        plan = tool.plan("index", {"vault": "vault-a"})
        await tool.execute(plan)

        assert spy.index_vault_calls == ["vault-a"]

    async def test_index_tool_with_a_path_indexes_one_document(self) -> None:
        spy = _SpyKnowledge()
        tool = IndexKnowledgeTool(spy)

        plan = tool.plan("index", {"vault": "vault-a", "path": "notes/one.md"})
        await tool.execute(plan)

        assert spy.index_document_calls == [("vault-a", "notes/one.md")]

    async def test_search_tool_delegates_to_the_knowledge_manager(self) -> None:
        spy = _SpyKnowledge()
        tool = SearchKnowledgeTool(spy)

        plan = tool.plan("search", {"query": "deployment steps"})
        await tool.execute(plan)

        assert spy.search_calls == [("deployment steps", None)]

    def test_the_tools_hold_no_database_only_an_iknowledge(self) -> None:
        spy = _SpyKnowledge()
        index_tool = IndexKnowledgeTool(spy)
        search_tool = SearchKnowledgeTool(spy)
        assert isinstance(index_tool._knowledge, IKnowledge)  # noqa: SLF001
        assert isinstance(search_tool._knowledge, IKnowledge)  # noqa: SLF001
        assert not hasattr(index_tool, "_db")
        assert not hasattr(search_tool, "_db")
