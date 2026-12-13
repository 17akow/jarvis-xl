"""PreToolUse gate hook entrypoint (Phase 2D, Task 5).

Run by Claude Code as ``python -m backend.claude_code.hook`` for EVERY
tool call (matcher ``*``). Reads the PreToolUse JSON on stdin, asks
``gate.decide`` (pure), and prints the ``permissionDecision``. Verified
live in Task 0: this intercepts every tool call in headless mode, before
execution, even under ``bypassPermissions``.

**Fails SECURE, deliberately.** Claude Code's hook contract says a hook
that exits non-zero *without* a JSON decision is a non-blocking error and
the tool PROCEEDS. That is fail-OPEN. So this entrypoint wraps everything:
any error — bad stdin, missing scope, an unexpected exception — prints an
explicit ``deny`` and exits 0. There is no path where a failure lets a
tool through.

Config it reads from the environment (set by the launching tool, never by
the model): ``JARVIS_WORKSPACE_ROOT`` (the session's single workspace),
and optionally ``JARVIS_AUDIT_LOG`` (where to record native-tool
decisions — governed MCP calls are audited on execution instead, so they
are skipped here to avoid double-logging).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_JARVIS_MCP_PREFIX = "mcp__jarvis__"


def _output(permission: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": permission,
            "permissionDecisionReason": reason,
        }
    }


def _maybe_audit(tool_name: str, permission: str, reason: str) -> None:
    """Record a native-tool gate decision. Swallows every error — an audit
    hiccup must never change the decision or crash the hook. Skips governed
    MCP tools (the MCP server audits those when it executes them).
    """
    if tool_name.startswith(_JARVIS_MCP_PREFIX):
        return
    audit_path = os.environ.get("JARVIS_AUDIT_LOG")
    if not audit_path:
        return
    try:
        from backend.security.audit import AuditEntry, AuditLog

        key: bytes | None
        try:
            from backend.security.secrets import get_or_create_hmac_key

            key = get_or_create_hmac_key()
        except Exception:
            key = None
        AuditLog(Path(audit_path), hmac_key=key).record(
            AuditEntry(
                tool="claude_code",
                operation=f"gate.{tool_name}",
                decision="allow" if permission == "allow" else "blocked",
                outcome="success" if permission == "allow" else "refused",
                target="[gate]",
                reason=reason,
                duration_ms=0.0,
                permissions=("claude_code.gate",),
                component="ClaudeCodeGate",
            )
        )
    except Exception:
        pass


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        tool_name = str(payload.get("tool_name", ""))
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}

        workspace = os.environ.get("JARVIS_WORKSPACE_ROOT", "")
        if not workspace:
            print(json.dumps(_output("deny", "no workspace scope configured for this session")))
            return 0

        from backend.claude_code.gate import decide

        decision = decide(tool_name, tool_input, workspace_root=Path(workspace))
        _maybe_audit(tool_name, decision.permission, decision.reason)
        print(json.dumps(_output(decision.permission, decision.reason)))
        return 0
    except Exception as exc:  # fail SECURE — any error denies
        print(json.dumps(_output("deny", f"gate error, denied: {exc.__class__.__name__}")))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
