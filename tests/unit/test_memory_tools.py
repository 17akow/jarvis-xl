"""Memory tools over the REAL governed path (Phase 3): remember_fact (L1) and
recall_facts (L0) invoked through a real Tool Manager + Policy Engine + audit
into a real Memory Manager — the quota-free ``/tool`` path (no LLM). Proves
tiers, argument validation, and that provenance is stamped from context, not
from the caller/model.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.memory_harness import MemoryStack, open_stack

from backend.core.logging import reset_current_session_id, set_current_session_id
from backend.managers.tool_manager import ToolManager
from backend.managers.vector_store import VectorStore
from backend.security.audit import AuditLog
from backend.security.blocklist import PROJECT_ROOT
from backend.tools.memory import RecallFactsTool, RememberFactTool


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[MemoryStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


def _manager(stack: MemoryStack) -> ToolManager:
    tools = {
        "remember_fact": RememberFactTool(stack.memory),
        "recall_facts": RecallFactsTool(stack.memory),
    }
    return ToolManager(tools=tools, audit_log=AuditLog(stack.audit_path))


class TestRememberFactGoverned:
    async def test_remember_is_l1_auto_allowed_and_stores(self, stack: MemoryStack) -> None:
        manager = _manager(stack)
        env = await manager.invoke(
            "remember_fact",
            "remember",
            {"subject": "deadline", "value": "Friday", "supporting_text": "deadline is Friday"},
        )
        assert env["status"] == "success"  # L1 -> no approval prompt needed
        assert env["result"]["stored"] is True

        facts = await stack.memory.recall(subject="deadline")
        assert [f.value for f in facts] == ["Friday"]

        # Audited by BOTH the tool manager (allow) and the memory manager.
        records = [json.loads(x) for x in stack.audit_path.read_text().splitlines()]
        assert any(r["tool"] == "remember_fact" and r["decision"] == "allow" for r in records)
        assert any(r["tool"] == "memory" and r["operation"] == "remember" for r in records)

    async def test_provenance_source_ref_comes_from_session_context(
        self, stack: MemoryStack
    ) -> None:
        token = set_current_session_id("session-XYZ")
        try:
            await _manager(stack).invoke(
                "remember_fact", "remember", {"subject": "pet", "value": "cat"}
            )
        finally:
            reset_current_session_id(token)

        fact = (await stack.memory.recall(subject="pet"))[0]
        # The tool stamped the durable session as source_ref, not the model.
        assert fact.provenance.source_ref == "session-XYZ"
        assert fact.provenance.created_by == "tool:remember_fact"

    async def test_missing_value_is_a_validation_error(self, stack: MemoryStack) -> None:
        env = await _manager(stack).invoke("remember_fact", "remember", {"subject": "x"})
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"


class TestRecallFactsGoverned:
    async def test_recall_is_l0_and_returns_provenance(self, stack: MemoryStack) -> None:
        manager = _manager(stack)
        await manager.invoke("remember_fact", "remember", {"subject": "city", "value": "Tashkent"})

        env = await manager.invoke("recall_facts", "recall", {"subject": "city"})
        assert env["status"] == "success"
        assert env["result"]["count"] == 1
        fact = env["result"]["facts"][0]
        assert fact["value"] == "Tashkent"
        assert "source" in fact and "created_by" in fact  # provenance surfaced


@pytest.mark.integration
class TestSemanticRecallThroughTheFullGovernedPath:
    """The acceptance-gate scenario end to end, through the SAME governed
    /tool path a WS client uses: remember_fact stores in one wording,
    recall_facts (different wording) finds it by MEANING — using the REAL
    Qdrant-embedded VectorStore + real fastembed model, not the fast fake
    used elsewhere in this file. LLM-free (local embeddings, no quota).
    """

    async def test_remember_then_recall_with_different_wording_via_tools(
        self, tmp_path: Path
    ) -> None:
        real_vectors = VectorStore(tmp_path / "qdrant", PROJECT_ROOT / "data" / "models")
        await real_vectors.initialize()
        stack = await open_stack(tmp_path, vector_store=real_vectors)
        try:
            manager = _manager(stack)
            remember_env = await manager.invoke(
                "remember_fact",
                "remember",
                {
                    "subject": "project deadline",
                    "value": "Friday",
                    "supporting_text": "my project deadline is Friday",
                },
            )
            assert remember_env["status"] == "success"

            recall_env = await manager.invoke(
                "recall_facts", "recall", {"query": "when do I need to have the project finished"}
            )
            assert recall_env["status"] == "success"
            values = [f["value"] for f in recall_env["result"]["facts"]]
            assert "Friday" in values, (
                "the governed /tool path must find the fact by meaning through "
                "the real embedding model, not just keyword overlap"
            )
        finally:
            await stack.close()
            await real_vectors.shutdown()
