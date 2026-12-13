"""Knowledge tools over the REAL governed path (Phase 4): index_knowledge
(L1) and search_knowledge (L0) invoked through a real Tool Manager + Policy
Engine + audit into a real Knowledge Manager — mirrors
``tests/unit/test_memory_tools.py``. Also verifies the Agent catalog wiring
(Task 3) maps both function names onto these exact (tool, operation) pairs.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.knowledge_harness import KnowledgeStack, open_stack, write_note

from backend.agents import catalog
from backend.core.interfaces import RiskTier
from backend.managers.tool_manager import ToolManager
from backend.managers.vector_store import VectorStore
from backend.security.audit import AuditLog
from backend.security.blocklist import PROJECT_ROOT
from backend.tools.knowledge import IndexKnowledgeTool, SaveNoteTool, SearchKnowledgeTool


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[KnowledgeStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setattr(
        "backend.security.vaults.VAULT_REGISTRY", {"vault": root}, raising=True
    )
    return root


def _manager(stack: KnowledgeStack) -> ToolManager:
    tools = {
        "index_knowledge": IndexKnowledgeTool(stack.knowledge),
        "search_knowledge": SearchKnowledgeTool(stack.knowledge),
        "save_note": SaveNoteTool(stack.knowledge),
    }
    return ToolManager(tools=tools, audit_log=AuditLog(stack.audit_path))


class TestIndexKnowledgeGoverned:
    async def test_index_is_l1_auto_allowed_and_indexes(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# A\nSafe legitimate content")
        manager = _manager(stack)

        env = await manager.invoke("index_knowledge", "index", {"vault": "vault"})
        assert env["status"] == "success"
        assert env["result"]["documents_indexed"] == 1

        records = [json.loads(x) for x in stack.audit_path.read_text().splitlines()]
        assert any(r["tool"] == "index_knowledge" and r["decision"] == "allow" for r in records)
        assert any(r["tool"] == "knowledge" and r["operation"] == "index_vault" for r in records)

    async def test_missing_vault_argument_is_a_validation_error(
        self, stack: KnowledgeStack
    ) -> None:
        env = await _manager(stack).invoke("index_knowledge", "index", {})
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"

    async def test_an_unregistered_vault_is_a_governed_error_not_a_crash(
        self, stack: KnowledgeStack
    ) -> None:
        env = await _manager(stack).invoke("index_knowledge", "index", {"vault": "no-such-vault"})
        assert env["status"] == "error"


class TestSearchKnowledgeGoverned:
    async def test_search_is_l0_and_returns_source_attribution(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# A\nSafe legitimate content")
        manager = _manager(stack)
        await manager.invoke("index_knowledge", "index", {"vault": "vault"})

        env = await manager.invoke(
            "search_knowledge", "search", {"query": "safe legitimate content"}
        )
        assert env["status"] == "success"
        assert env["result"]["count"] == 1
        chunk = env["result"]["chunks"][0]
        assert chunk["vault"] == "vault"
        assert chunk["document"] == "a.md"
        assert "score" in chunk

    async def test_missing_query_argument_is_a_validation_error(
        self, stack: KnowledgeStack
    ) -> None:
        env = await _manager(stack).invoke("search_knowledge", "search", {})
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"


class TestCatalogWiring:
    """Task 3: index_knowledge/search_knowledge must be exposed to the Agent
    the same way remember_fact/recall_facts were.
    """

    def test_both_functions_are_in_the_catalog(self) -> None:
        assert "index_knowledge" in catalog.names()
        assert "search_knowledge" in catalog.names()

    def test_index_knowledge_maps_to_the_knowledge_tool(self) -> None:
        entry = catalog.lookup("index_knowledge")
        assert entry is not None
        assert (entry.tool, entry.operation) == ("index_knowledge", "index")

    def test_search_knowledge_maps_to_the_knowledge_tool(self) -> None:
        entry = catalog.lookup("search_knowledge")
        assert entry is not None
        assert (entry.tool, entry.operation) == ("search_knowledge", "search")

    def test_search_knowledge_query_argument_is_required(self) -> None:
        entry = catalog.lookup("search_knowledge")
        assert entry is not None
        assert entry.spec.parameters["required"] == ["query"]


@pytest.mark.integration
class TestSemanticSearchThroughTheFullGovernedPath:
    """The acceptance-gate scenario end to end, through the SAME governed
    ``/tool`` path a WS client uses: index a small real vault, then search
    with DIFFERENT wording than the note itself uses — using the REAL
    Qdrant-embedded VectorStore + real fastembed model. LLM-free.
    """

    async def test_index_then_search_with_different_wording_via_tools(
        self, tmp_path: Path, vault: Path
    ) -> None:
        real_vectors = VectorStore(tmp_path / "qdrant", PROJECT_ROOT / "data" / "models")
        await real_vectors.initialize()
        stack = await open_stack(tmp_path, vector_store=real_vectors)
        try:
            write_note(
                vault,
                "deploys.md",
                "# Deployment Runbook\n"
                "Ship the release every Friday afternoon after the review meeting.",
            )
            manager = _manager(stack)
            index_env = await manager.invoke("index_knowledge", "index", {"vault": "vault"})
            assert index_env["status"] == "success"

            search_env = await manager.invoke(
                "search_knowledge",
                "search",
                {"query": "when do we usually push new versions out"},
            )
            assert search_env["status"] == "success"
            assert search_env["result"]["count"] > 0
            chunk = search_env["result"]["chunks"][0]
            assert chunk["document"] == "deploys.md"
            assert chunk["vault"] == "vault", (
                "the governed /tool path must find the note by MEANING through the "
                "real embedding model, not just keyword overlap, and cite its source"
            )
        finally:
            await stack.close()
            await real_vectors.shutdown()


class TestSaveNoteGoverned:
    """``save_note`` over the real Tool Manager + Policy Engine.

    The tier is the whole point of the tool: writing something NEW must not
    interrupt the owner, and replacing something they wrote must.
    """

    async def test_creating_a_note_is_l1_auto_allowed_and_lands_in_the_vault(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        env = await _manager(stack).invoke(
            "save_note",
            "save",
            {"vault": "vault", "path": "Meetings/monday.md", "content": "# Monday\nAgenda."},
        )

        assert env["status"] == "success"
        assert env["result"]["created"] is True
        assert (vault / "Meetings" / "monday.md").is_file()

        records = [json.loads(x) for x in stack.audit_path.read_text().splitlines()]
        assert any(r["tool"] == "save_note" and r["decision"] == "allow" for r in records)

    async def test_creating_declares_l1_and_overwriting_declares_l2(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """The tier is declared by the TOOL per operation (RiskTier's
        contract), and it is what makes the Policy Engine prompt."""
        tool = SaveNoteTool(stack.knowledge)
        base = {"vault": "vault", "path": "a.md", "content": "x"}

        assert tool.plan("save", base).tier is RiskTier.L1_REVERSIBLE
        assert tool.plan("save", {**base, "mode": "append"}).tier is RiskTier.L1_REVERSIBLE
        assert tool.plan("save", {**base, "mode": "overwrite"}).tier is RiskTier.L2_DESTRUCTIVE

    async def test_overwriting_requires_approval_and_is_denied_without_one(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "precious.md", "# Precious\nWritten by hand.")

        env = await _manager(stack).invoke(
            "save_note",
            "save",
            {"vault": "vault", "path": "precious.md", "content": "gone", "mode": "overwrite"},
            approval_callback=None,
        )

        # Specifically an APPROVAL refusal — "not success" alone would also
        # pass if the write had failed for some unrelated reason, which
        # would leave the actual guarantee untested.
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"
        assert "not approved" in env["error"]["message"]
        assert "by hand" in (vault / "precious.md").read_text(encoding="utf-8")

    async def test_creating_over_an_existing_note_is_refused_not_silently_merged(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "notes.md", "# Notes\nOriginal.")

        env = await _manager(stack).invoke(
            "save_note", "save", {"vault": "vault", "path": "notes.md", "content": "new"}
        )

        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"
        assert "Original." in (vault / "notes.md").read_text(encoding="utf-8")

    async def test_a_path_escaping_the_vault_is_a_governed_error_not_a_crash(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        env = await _manager(stack).invoke(
            "save_note", "save", {"vault": "vault", "path": "../escape.md", "content": "x"}
        )
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"

    async def test_an_unknown_mode_is_rejected_before_anything_is_written(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        env = await _manager(stack).invoke(
            "save_note",
            "save",
            {"vault": "vault", "path": "a.md", "content": "x", "mode": "obliterate"},
        )
        assert env["status"] == "error"
        assert not (vault / "a.md").exists()

    async def test_a_saved_note_is_findable_through_the_governed_search(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Write and index are one call, so the owner never has to be told
        to re-index before their own note comes back."""
        manager = _manager(stack)
        await manager.invoke(
            "save_note",
            "save",
            {
                "vault": "vault",
                "path": "runbook.md",
                "content": "# Runbook\nShip the release every Friday afternoon.",
            },
        )

        env = await manager.invoke(
            "search_knowledge", "search", {"query": "Ship the release every Friday afternoon"}
        )
        assert env["status"] == "success"
        assert env["result"]["count"] > 0
        assert env["result"]["chunks"][0]["document"] == "runbook.md"

    def test_the_catalog_exposes_save_note_onto_this_exact_tool(self) -> None:
        assert "save_note" in catalog.names()
        entry = catalog.lookup("save_note")
        assert (entry.tool, entry.operation) == ("save_note", "save")

    def test_the_catalog_offers_vault_names_not_workspace_names(self) -> None:
        """A vault is not a workspace since they were split; offering the
        model the wrong list produces refusals it cannot diagnose."""
        entry = catalog.lookup("save_note")
        described = entry.spec.parameters["properties"]["vault"]["description"]
        assert "vault" in described.lower()
        assert "workspace" not in described.lower()
