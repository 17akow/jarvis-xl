"""Memory tools (Phase 3) — the governed, surfaced way a fact gets created
or recalled.

``remember_fact`` (L1, auto-approved + audited) and ``recall_facts`` (L0) are
thin ``ITool`` adapters: they validate arguments and delegate to the Memory
Manager, which is the ONLY component that writes memory (the write arbiter).
The tools hold an ``IMemory`` reference and call its public API — they never
touch storage, and they cannot bypass provenance or conflict detection
(those live in the Memory Manager). This makes fact creation a governed
action like any other: it goes through the Tool Manager (policy + audit) AND
the Memory Manager (provenance + conflict + its own audit), never a hidden
side effect (Task 4 / AGENTS.md §14).

Provenance the tool stamps (not trusted from the model): the durable session
id (from context) as ``source_ref``, ``tool:remember_fact`` as ``created_by``,
and ``user_statement`` as the source type. The model supplies only the
subject, value, and the raw supporting text.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from backend.core.interfaces import IMemory, ITool, Provenance, RiskTier, ToolPlan
from backend.core.logging import get_correlation_id, get_current_session_id
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.managers.memory_manager import MemoryProvenanceError

_MAX_RECALL = 20


def _require_str(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or value.strip() == "":
        raise ToolValidationError(f"Argument {key!r} is required and must be a non-empty string.")
    return value


def _optional_str(arguments: Mapping[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolValidationError(f"Argument {key!r} must be a string if provided.")
    return value


@dataclass(frozen=True, slots=True)
class _RememberParams:
    subject: str
    value: str
    supporting_text: str


class RememberFactTool(ITool):
    """Store a fact through the Memory Manager. L1: reversible in spirit
    (a later contradiction supersedes it, nothing is destroyed), so
    auto-approved and audited — no per-write approval prompt for the owner
    asking JARVIS to remember something.
    """

    _OPERATIONS = frozenset({"remember"})

    def __init__(self, memory: IMemory) -> None:
        self._memory = memory

    @property
    def name(self) -> str:
        return "remember_fact"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['remember'])."
            )
        subject = _require_str(arguments, "subject")
        value = _require_str(arguments, "value")
        # The raw statement the fact came from; falls back to the value if
        # the caller gives nothing better. Provenance is still complete.
        supporting = _optional_str(arguments, "supporting_text") or value
        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=RiskTier.L1_REVERSIBLE,
            required_permissions=("memory.write",),
            audit_target=subject,
            blocked_reason=None,
            params=_RememberParams(subject=subject, value=value, supporting_text=supporting),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_RememberParams, plan.params)
        # source_ref = the durable session this was said in, so a fact can be
        # traced to its conversation. Falls back to the correlation id, then a
        # literal, so provenance is always complete (non-empty).
        source_ref = get_current_session_id() or get_correlation_id() or "direct"
        provenance = Provenance(
            source_type="user_statement",
            source_ref=source_ref,
            created_by="tool:remember_fact",
            supporting_text=params.supporting_text,
        )
        try:
            fact = await self._memory.remember(
                subject=params.subject, value=params.value, provenance=provenance
            )
        except MemoryProvenanceError as exc:
            raise ToolValidationError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - normalized to a tool error
            raise ToolExecutionError("Failed to store the fact.") from exc
        return {
            "stored": True,
            "subject": fact.subject,
            "value": fact.value,
            "fact_id": fact.id,
            "source": f"{fact.provenance.source_type}:{fact.provenance.source_ref}",
            "created_at": fact.created_at,
        }


class RecallFactsTool(ITool):
    """Retrieve stored facts through the Memory Manager. L0: read-only."""

    _OPERATIONS = frozenset({"recall"})

    def __init__(self, memory: IMemory) -> None:
        self._memory = memory

    @property
    def name(self) -> str:
        return "recall_facts"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['recall'])."
            )
        subject = _optional_str(arguments, "subject")
        query = _optional_str(arguments, "query")
        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=RiskTier.L0_READ_ONLY,
            required_permissions=("memory.read",),
            audit_target=subject or query or "(recent)",
            blocked_reason=None,
            params=(subject, query),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        subject, query = cast("tuple[str | None, str | None]", plan.params)
        facts = await self._memory.recall(subject=subject, query=query, limit=_MAX_RECALL)
        return {
            "count": len(facts),
            "facts": [
                {
                    "subject": f.subject,
                    "value": f.value,
                    "confidence": f.confidence,
                    "source": f"{f.provenance.source_type}:{f.provenance.source_ref}",
                    "created_by": f.provenance.created_by,
                    "created_at": f.created_at,
                }
                for f in facts
            ],
        }
