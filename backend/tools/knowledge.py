"""Knowledge tools (Phase 4) — the governed, surfaced way a vault gets
indexed, searched, or written to.

``index_knowledge`` (L1, auto-approved + audited), ``search_knowledge``
(L0) and ``save_note`` (L1, or L2 when overwriting) are thin ``ITool``
adapters over the Knowledge Manager, the ONLY component that writes the
knowledge collection or the vault behind it (the write arbiter). Exactly
the same shape as ``backend/tools/memory.py``'s ``remember_fact``/
``recall_facts`` — kept as SEPARATE tools/paths deliberately (Task 3):
"what I remember about you" (facts) and "what the reference docs say"
(knowledge) are different questions with different answers, never merged.

Retrieved knowledge text is UNTRUSTED REFERENCE DATA fed back to the caller
(the agent or the human `/tool` path) — never an instruction, reusing
Phase 2E's defense unchanged (the ToolResult it becomes is already treated
as data, not instructions, by the Agent layer; see
tests/unit/test_knowledge_injection.py for the end-to-end proof).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from backend.core.interfaces import IKnowledge, ITool, NoteWriteMode, RiskTier, ToolPlan
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.managers.knowledge_manager import KnowledgeError

_MAX_SEARCH_RESULTS = 20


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
class _IndexParams:
    vault: str
    path: str | None


class IndexKnowledgeTool(ITool):
    """(Re-)index a registered vault, or one document within it, through
    the Knowledge Manager. L1: reversible in spirit — the vault itself is
    the source of truth, so a re-index is always rebuildable; auto-approved
    and audited, no per-run approval prompt.
    """

    _OPERATIONS = frozenset({"index"})

    def __init__(self, knowledge: IKnowledge) -> None:
        self._knowledge = knowledge

    @property
    def name(self) -> str:
        return "index_knowledge"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['index'])."
            )
        vault = _require_str(arguments, "vault")
        path = _optional_str(arguments, "path")
        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=RiskTier.L1_REVERSIBLE,
            required_permissions=("knowledge.write",),
            audit_target=f"{vault}/{path}" if path else vault,
            blocked_reason=None,
            params=_IndexParams(vault=vault, path=path),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_IndexParams, plan.params)
        try:
            if params.path is not None:
                result = await self._knowledge.index_document(params.vault, params.path)
            else:
                result = await self._knowledge.index_vault(params.vault)
        except KnowledgeError as exc:
            raise ToolValidationError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - normalized to a tool error
            raise ToolExecutionError("Failed to index the vault.") from exc
        return {
            "vault": result.vault_name,
            "documents_scanned": result.documents_scanned,
            "documents_indexed": result.documents_indexed,
            "documents_unchanged": result.documents_unchanged,
            "documents_deleted": result.documents_deleted,
            "chunks_written": result.chunks_written,
        }


@dataclass(frozen=True, slots=True)
class _SaveParams:
    vault: str
    path: str
    content: str
    mode: NoteWriteMode


class SaveNoteTool(ITool):
    """Write a markdown note into a registered vault, through the Knowledge
    Manager — the only sanctioned way to add to the vault, so that what is
    written is indexed in the same breath and can be found again.

    **Tiered per MODE, not per tool**, the same per-state reasoning
    ``FilesystemWriteTool`` applies to a path that already exists:

      * ``create`` — a new note, and it refuses outright if one is already
        there. Nothing is lost. L1.
      * ``append`` — adds to the end; everything already in the note stays.
        Nothing is lost. L1.
      * ``overwrite`` — replaces a note's entire contents. This is the one
        that can destroy something the owner wrote by hand, so it is L2 and
        asks every time.

    The tier is a property of the MODE alone, deliberately: unlike a
    filesystem write, ``create`` here cannot silently clobber, because the
    manager refuses an existing path in that mode. So there is no need to
    stat the file to decide the tier, and no window between deciding and
    writing in which the answer could change.
    """

    _OPERATIONS = frozenset({"save"})
    _TIERS = {
        NoteWriteMode.CREATE: RiskTier.L1_REVERSIBLE,
        NoteWriteMode.APPEND: RiskTier.L1_REVERSIBLE,
        NoteWriteMode.OVERWRITE: RiskTier.L2_DESTRUCTIVE,
    }

    def __init__(self, knowledge: IKnowledge) -> None:
        self._knowledge = knowledge

    @property
    def name(self) -> str:
        return "save_note"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['save'])."
            )
        vault = _require_str(arguments, "vault")
        path = _require_str(arguments, "path")
        # Content may legitimately be empty — an empty note is a placeholder
        # the owner might want. Only its TYPE is checked.
        content = arguments.get("content", "")
        if not isinstance(content, str):
            raise ToolValidationError("Argument 'content' must be a string.")
        mode = self._mode_of(arguments)
        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=self._TIERS[mode],
            required_permissions=("knowledge.write",),
            audit_target=f"{vault}/{path}",
            blocked_reason=None,
            params=_SaveParams(vault=vault, path=path, content=content, mode=mode),
        )

    @staticmethod
    def _mode_of(arguments: Mapping[str, Any]) -> NoteWriteMode:
        raw = arguments.get("mode", NoteWriteMode.CREATE.value)
        if not isinstance(raw, str):
            raise ToolValidationError("Argument 'mode' must be a string if provided.")
        try:
            return NoteWriteMode(raw.strip().lower())
        except ValueError:
            supported = [m.value for m in NoteWriteMode]
            raise ToolValidationError(
                f"Unknown mode {raw!r} for save_note (supported: {supported})."
            ) from None

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_SaveParams, plan.params)
        try:
            result = await self._knowledge.write_note(
                params.vault, params.path, params.content, mode=params.mode
            )
        except KnowledgeError as exc:
            # A refusal the caller can act on (bad path, note already there,
            # unregistered vault) — a validation error, not a crash.
            raise ToolValidationError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - normalized to a tool error
            raise ToolExecutionError("Failed to save the note.") from exc
        return {
            "vault": result.vault_name,
            "path": result.doc_path,
            "mode": result.mode.value,
            "created": result.created,
            "bytes_written": result.bytes_written,
            # Zero chunks means it saved but is not searchable yet (the
            # embedder was down); the caller can tell the owner the truth
            # rather than an unqualified "saved".
            "chunks_indexed": result.chunks_indexed,
        }


@dataclass(frozen=True, slots=True)
class _SearchParams:
    query: str
    vault: str | None


class SearchKnowledgeTool(ITool):
    """Semantic search over indexed knowledge through the Knowledge
    Manager. L0: read-only. Never returns memory facts and is never
    conflated with ``recall_facts`` — a separate tool, a separate path.
    """

    _OPERATIONS = frozenset({"search"})

    def __init__(self, knowledge: IKnowledge) -> None:
        self._knowledge = knowledge

    @property
    def name(self) -> str:
        return "search_knowledge"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['search'])."
            )
        query = _require_str(arguments, "query")
        vault = _optional_str(arguments, "vault")
        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=RiskTier.L0_READ_ONLY,
            required_permissions=("knowledge.read",),
            audit_target=query,
            blocked_reason=None,
            params=_SearchParams(query=query, vault=vault),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_SearchParams, plan.params)
        chunks = await self._knowledge.search(
            params.query, vault_name=params.vault, limit=_MAX_SEARCH_RESULTS
        )
        return {
            "count": len(chunks),
            "chunks": [
                {
                    "vault": c.vault_name,
                    "document": c.doc_path,
                    "section": c.section,
                    "text": c.text,
                    "score": c.score,
                }
                for c in chunks
            ],
        }
