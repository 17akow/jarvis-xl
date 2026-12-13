"""The Memory Manager is the ONLY memory write arbiter (MEMORY.md §2/§26,
AGENTS.md §14) — enforced structurally AND behaviourally (Phase 3, Task 5).

Structural: no module other than the Memory Manager authors a write to the
``facts`` table. Behavioural: a tool that wants to store a fact must go
through the Memory Manager's public API (it holds an ``IMemory`` and calls it,
never a database connection), and it cannot slip a fact past provenance.
"""

from __future__ import annotations

import re
from pathlib import Path

from backend.core.interfaces import FactRecord, IMemory, Provenance
from backend.tools.memory import RememberFactTool

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"
MEMORY_MANAGER = BACKEND_ROOT / "managers" / "memory_manager.py"

# Row-level writes to the facts table (CREATE TABLE in migrations is not a
# row write and is excluded).
_FACT_WRITE = re.compile(r"(insert\s+into\s+facts|update\s+facts|delete\s+from\s+facts)", re.I)


def test_only_the_memory_manager_writes_the_facts_table() -> None:
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        if path == MEMORY_MANAGER:
            continue
        if _FACT_WRITE.search(path.read_text()):
            offenders.append(str(path.relative_to(BACKEND_ROOT.parent)))
    assert offenders == [], (
        "Only the Memory Manager may write the facts table (write arbiter). "
        f"Offending modules: {offenders}"
    )


def test_the_memory_manager_actually_writes_facts() -> None:
    """Guard against the scan passing vacuously."""
    assert _FACT_WRITE.search(MEMORY_MANAGER.read_text())


class _SpyMemory(IMemory):
    """Records calls; the tool must reach memory ONLY through this API."""

    def __init__(self) -> None:
        self.remember_calls: list[Provenance] = []

    async def remember(
        self, *, subject: str, value: str, provenance: Provenance, confidence: float = 0.8
    ) -> FactRecord:
        self.remember_calls.append(provenance)
        return FactRecord(
            id="fake",
            subject=subject,
            value=value,
            confidence=confidence,
            provenance=provenance,
            is_current=True,
            created_at="2026-01-01",
            updated_at="2026-01-01",
        )

    async def recall(
        self,
        *,
        subject: str | None = None,
        query: str | None = None,
        source_ref: str | None = None,
        limit: int = 20,
        include_superseded: bool = False,
    ) -> list[FactRecord]:
        return []


class TestToolGoesThroughTheArbiter:
    async def test_remember_tool_delegates_to_the_memory_manager(self) -> None:
        spy = _SpyMemory()
        tool = RememberFactTool(spy)

        plan = tool.plan("remember", {"subject": "deadline", "value": "Friday"})
        await tool.execute(plan)

        # The write went through IMemory.remember, with tool-stamped provenance
        # (the model does not set provenance).
        assert len(spy.remember_calls) == 1
        prov = spy.remember_calls[0]
        assert prov.created_by == "tool:remember_fact"
        assert prov.source_type == "user_statement"
        assert prov.source_ref  # non-empty (from context / fallback)

    def test_the_tool_holds_no_database_only_an_imemory(self) -> None:
        # Structural: the tool's only collaborator is an IMemory. It has no
        # DatabaseManager / connection, so it cannot write storage directly.
        tool = RememberFactTool(_SpyMemory())
        assert isinstance(tool._memory, IMemory)  # noqa: SLF001
        assert not hasattr(tool, "_db")
