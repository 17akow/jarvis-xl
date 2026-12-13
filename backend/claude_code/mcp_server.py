"""The JARVIS governed MCP server (Phase 2D, Task 5).

This is what makes Model B-mcp *real*: Claude Code's native mutating
tools are denied by the gate hook, so to run a command or write a file it
MUST call one of the tools this server exposes — and each of those calls
goes **literally through a ``ToolManager``**, the same choke point the
terminal tool uses, with the same command policy, credential blocklist,
sandbox, risk tiers, and hash-chained audit. There is no second execution
path; there is no raw shell.

It runs as a subprocess of ``claude`` (stdio MCP transport) and is
configured entirely from the environment set by the launching tool (never
by the model):

  - ``JARVIS_WORKSPACE_NAME`` / ``JARVIS_WORKSPACE_ROOT`` — the session's
    single workspace; everything is jailed to it.
  - ``JARVIS_GRANT_FILE`` — the session grant (ceilings/revocation).
  - ``JARVIS_AUDIT_LOG`` — the shared hash-chained audit log.

**Where the session grant plugs in.** The grant is the ToolManager's
approval callback: an L2 action (running ``pytest``, overwriting a file)
is "approved" iff the grant still covers it — no live prompt. When a
ceiling/revocation hits, the callback returns False, the ToolManager
denies and audits it, and Claude Code sees the refusal. The grant is only
ever consulted AFTER the absolute policy has already permitted the action
(the ToolManager only calls the approval callback for L2/L3), so a grant
can never turn a DENY into an ALLOW. L0/L1 actions (reads, brand-new
files, ``git status``) auto-allow and don't spend the action ceiling.

**Honest framing.** "Through the Tool Manager" here means the identical
governance *code* — ``ToolManager`` + ``command_policy`` + ``blocklist``
+ ``sandbox`` + HMAC ``audit`` — hosted in this subprocess, not the same
in-process object as the backend's ToolManager. They share the security
modules and the one audit log (cross-process locked), not an instance.

Minimal MCP: newline-delimited JSON-RPC 2.0 over stdio, implementing
``initialize`` / ``tools/list`` / ``tools/call`` / ``ping``. No third-
party SDK (PROJECT_RULES.md §21 — add deps only when forced); every byte
is unit-testable by feeding it JSON-RPC lines.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from backend.core.interfaces import ToolApprovalRequest
from backend.managers.tool_manager import ToolManager
from backend.security.audit import AuditLog
from backend.security.blocklist import PathValidator
from backend.tools.filesystem import FilesystemWriteTool
from backend.tools.terminal import TerminalTool

_PROTOCOL_VERSION = "2025-06-18"

# The tools Claude Code may call (it sees them as ``mcp__jarvis__<name>``).
_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "terminal_run",
        "description": (
            "Run an allowlisted shell command in the session workspace, under "
            "JARVIS policy + sandbox. Use instead of the (blocked) Bash tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    {
        "name": "fs_write",
        "description": (
            "Create or overwrite a file inside the session workspace (writes "
            "outside it, or to credential files, are denied). Use instead of "
            "the (blocked) Write/Edit tools."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "fs_mkdir",
        "description": "Create a directory inside the session workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
]


class GovernedMCPServer:
    """Owns the ToolManager + grant and answers MCP requests."""

    def __init__(
        self,
        *,
        workspace_name: str,
        workspace_root: Path,
        grant_file: Path,
        audit_path: Path,
        hmac_key: bytes | None,
    ) -> None:
        from backend.claude_code.session_grant import GrantStore

        self._workspace_name = workspace_name
        self._workspace_root = workspace_root.resolve()
        audit = AuditLog(audit_path, hmac_key=hmac_key)
        self._grant = GrantStore(grant_file, audit)
        # Jailed to the SINGLE session workspace: the terminal tool's path
        # containment and the write validator both use only this root, and
        # the write tool refuses credential files even inside it.
        validator = PathValidator(
            allowed_roots=(self._workspace_root,), base_dir=self._workspace_root
        )
        self._manager = ToolManager(
            tools={
                "terminal": TerminalTool(workspace_scope=(workspace_name, self._workspace_root)),
                "filesystem_write": FilesystemWriteTool(validator),
            },
            audit_log=audit,
        )

    async def _grant_callback(self, request: ToolApprovalRequest) -> bool:
        """The session grant IS the approval authority for L2 actions."""
        decision = self._grant.authorize_action(f"{request.tool}:{request.operation}")
        return decision.allowed

    async def _invoke(self, tool: str, operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._manager.invoke(
            tool, operation, arguments, approval_callback=self._grant_callback
        )

    # -- MCP dispatch ---------------------------------------------------

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC message; return a response dict, or None for
        a notification (no response expected).
        """
        method = message.get("method")
        msg_id = message.get("id")

        if method == "initialize":
            params = message.get("params") or {}
            return _ok(
                msg_id,
                {
                    "protocolVersion": params.get("protocolVersion", _PROTOCOL_VERSION),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "jarvis", "version": "0.1.0"},
                },
            )
        if method == "ping":
            return _ok(msg_id, {})
        if method == "tools/list":
            return _ok(msg_id, {"tools": _TOOL_SCHEMAS})
        if method == "tools/call":
            return _ok(msg_id, self._call_tool(message.get("params") or {}))
        if method is not None and method.startswith("notifications/"):
            return None
        if msg_id is None:
            return None  # unknown notification
        return _err(msg_id, -32601, f"method not found: {method}")

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            envelope = asyncio.run(self._route(name, arguments))
        except Exception as exc:  # never leak a stack trace to the model
            return _tool_content(f"internal error: {exc.__class__.__name__}", is_error=True)

        text = json.dumps(envelope)
        return _tool_content(text, is_error=(envelope.get("status") == "error"))

    async def _route(self, name: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "terminal_run":
            command = str(arguments.get("command", ""))
            return await self._invoke(
                "terminal", "run", {"workspace": self._workspace_name, "command": command}
            )
        if name == "fs_write":
            return await self._invoke(
                "filesystem_write",
                "write",
                {"path": str(arguments.get("path", "")), "content": arguments.get("content", "")},
            )
        if name == "fs_mkdir":
            return await self._invoke(
                "filesystem_write", "mkdir", {"path": str(arguments.get("path", ""))}
            )
        return {
            "status": "error",
            "tool": str(name),
            "error": {"type": "ValidationError", "message": f"unknown tool: {name!r}"},
        }

    # -- stdio loop -----------------------------------------------------

    def serve(self, stdin: Any, stdout: Any) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response) + "\n")
                stdout.flush()

    @classmethod
    def from_env(cls) -> GovernedMCPServer:
        name = os.environ["JARVIS_WORKSPACE_NAME"]
        root = Path(os.environ["JARVIS_WORKSPACE_ROOT"])
        grant_file = Path(os.environ["JARVIS_GRANT_FILE"])
        audit_path = Path(os.environ["JARVIS_AUDIT_LOG"])
        key: bytes | None
        try:
            from backend.security.secrets import get_or_create_hmac_key

            key = get_or_create_hmac_key()
        except Exception:
            key = None
        return cls(
            workspace_name=name,
            workspace_root=root,
            grant_file=grant_file,
            audit_path=audit_path,
            hmac_key=key,
        )


def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_content(text: str, *, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def main() -> int:
    GovernedMCPServer.from_env().serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
