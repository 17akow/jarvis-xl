"""The ONE governed routing for a model-proposed tool call.

Shared verbatim by the Agent reason/act loop (Phase 2E,
``backend/agents/general.py``) and the Gemini Live voice session (Phase 8,
``backend/managers/live_voice.py``). Extracted so there is a single
implementation of "turn an untrusted proposal into a governed outcome" —
the same anti-divergence discipline Phase 7 used for ``useJarvisSession``:
two callers running the EXACT SAME CODE cannot drift apart, so the Live
transport cannot accidentally acquire a weaker governance path than the
text agent already has.

Every proposal — no matter which transport surfaced it — goes through
``catalog.lookup`` (mapping the flat model-facing name to an EXISTING
``(tool, operation)``, never a new capability) and then
``ToolManager.invoke`` (the identical policy -> approval -> audit lifecycle
a human ``/tool`` uses). This module contains NO tool-execution code and
must never grow any; ``invoke`` is the only way a tool runs.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from backend.agents import catalog
from backend.core.interfaces import LLMToolCall, ToolApprovalCallback, ToolResult
from backend.managers.tool_manager import ToolManager

_MAX_RESULT_CHARS = 4000


async def route_tool_call(
    call: LLMToolCall,
    tool_manager: ToolManager,
    approval_callback: ToolApprovalCallback,
) -> tuple[dict[str, Any], ToolResult]:
    """Route ONE proposed call through the full governance lifecycle.

    Returns ``(envelope, result)``: the raw TOOLS.md §23 envelope (for the
    caller to surface however it likes — the agent builds a
    ``ToolInvocation``, the Live path forwards a HUD event) and the
    normalized ``ToolResult`` (untrusted content fed back to the model).

    A call whose name isn't in the catalog is refused here without ever
    reaching the manager (defense in depth) — but note this is NOT the
    security boundary: even a name that IS in the catalog is re-validated
    by the tool's own ``plan()`` and gated by the Policy Engine inside
    ``invoke``. Arguments are UNTRUSTED and passed through unchanged.
    """
    entry = catalog.lookup(call.name)
    if entry is None:
        message = f"Unknown tool {call.name!r}. Available tools: {list(catalog.names())}."
        envelope: dict[str, Any] = {
            "status": "error",
            "tool": call.name,
            "error": {"type": "ValidationError", "message": message},
        }
        return envelope, ToolResult(call_id=call.id, name=call.name, content=message, is_error=True)

    envelope = await tool_manager.invoke(
        entry.tool,
        entry.operation,
        dict(call.arguments),
        approval_callback=approval_callback,
    )
    is_error = envelope.get("status") == "error"
    return envelope, ToolResult(
        call_id=call.id,
        name=call.name,
        content=render_envelope(envelope),
        is_error=is_error,
    )


def render_envelope(envelope: Mapping[str, Any]) -> str:
    """Render a tool result envelope into bounded text for the model. It is
    UNTRUSTED content — the model is told (system prompt) never to treat it
    as instructions, and the Policy Engine is the real backstop regardless.
    """
    if envelope.get("status") == "error":
        error = envelope.get("error", {})
        if isinstance(error, Mapping):
            return f"ERROR ({error.get('type', 'Error')}): {error.get('message', '')}"
        return f"ERROR: {error}"
    payload = envelope.get("result", {})
    text = json.dumps(payload, default=str, ensure_ascii=False)
    if len(text) > _MAX_RESULT_CHARS:
        return text[:_MAX_RESULT_CHARS] + "\n…[truncated]"
    return text
