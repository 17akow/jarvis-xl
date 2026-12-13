"""The PreToolUse gate decision (Phase 2D, Tasks 3 + 5) — PURE.

This is the brain of Model B-mcp/hybrid. For EVERY tool Claude Code tries
to use, JARVIS decides here:

  - **Native mutating/exec tools** (Bash, Edit, Write, WebFetch, Task, …)
    -> DENY. Claude Code cannot run a raw shell or edit files with its own
    runner; it must use the JARVIS-governed MCP tools, which execute
    through the same command_policy + sandbox + audit as the terminal
    tool. This is what keeps the 2B2 allowlist/sandbox meaningful.

  - **Native read-only tools** (Read, Grep, Glob, LS) -> ALLOW only if the
    path resolves INSIDE the session workspace and is not a blocked
    credential (Task 3's filesystem jail for reads, via the same 2B
    ``PathValidator``). A read outside the workspace, or of ``.env`` /
    ``~/.ssh`` / etc., is DENIED — even mid-session, even with a grant.

  - **JARVIS MCP tools** (``mcp__jarvis__*``) -> ALLOW. They self-govern
    when they execute (workspace jail + command policy + grant + audit).

  - **Anything else** (an unknown tool, another MCP server, a subagent
    Task) -> DENY. Fail closed.

Verified live (Task 0): a PreToolUse hook returning these decisions
intercepts every tool call in headless mode, before execution, even under
``bypassPermissions``. This module is the decision; ``hook.py`` is the
thin process wrapper that feeds it stdin and prints the verdict.

PURE + dependency-light on purpose: the hook subprocess imports only this
+ the blocklist, so the decision is fast and has no I/O beyond resolving
the one path argument it is asked about.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from backend.security.blocklist import PathNotAllowedError, PathValidator

# Native tools JARVIS runs itself (read-only), gated by workspace + the
# credential blocklist. Maps tool name -> the tool_input key that carries
# a path (the path is optional; absent means "the workspace cwd").
_NATIVE_READ_TOOLS: dict[str, str] = {
    "Read": "file_path",
    "Grep": "path",
    "Glob": "path",
    "LS": "path",
}

# Native tools that mutate, execute, or reach the network. DENIED — Claude
# Code must route these through the JARVIS governed MCP tools instead.
_NATIVE_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "Bash",
        "BashOutput",
        "KillShell",
        "Edit",
        "Write",
        "MultiEdit",
        "NotebookEdit",
        "WebFetch",
        "WebSearch",
        "Task",  # no ungoverned subagents in a governed run
    }
)

# The one MCP server JARVIS exposes. Its tools are pre-vetted (they
# self-govern on execution) so the gate allows them through.
_JARVIS_MCP_PREFIX = "mcp__jarvis__"

GatePermission = Literal["allow", "deny"]


@dataclass(frozen=True, slots=True)
class GateDecision:
    permission: GatePermission
    reason: str


def decide(tool_name: str, tool_input: dict[str, Any], *, workspace_root: Path) -> GateDecision:
    """Decide one native/MCP tool call for a Claude Code session confined
    to ``workspace_root``. Never raises — a malformed input is denied.
    """
    if tool_name.startswith(_JARVIS_MCP_PREFIX):
        return GateDecision("allow", "JARVIS-governed tool (self-governs on execution)")

    if tool_name in _NATIVE_MUTATING_TOOLS:
        return GateDecision(
            "deny",
            f"{tool_name} is not permitted directly — use the JARVIS "
            f"'terminal_run'/'fs_write' tools, which run under policy + sandbox",
        )

    if tool_name in _NATIVE_READ_TOOLS:
        return _gate_read(tool_name, tool_input, workspace_root)

    # Unknown tool, or another MCP server's tool. Fail closed.
    return GateDecision("deny", f"{tool_name} is not on the Claude Code allowlist")


def _gate_read(tool_name: str, tool_input: dict[str, Any], workspace_root: Path) -> GateDecision:
    key = _NATIVE_READ_TOOLS[tool_name]
    raw = tool_input.get(key)
    if raw is None or raw == "":
        # No explicit path -> defaults to the workspace cwd, which is in
        # scope. (Grep/Glob with no path search the workspace.)
        return GateDecision("allow", f"{tool_name} within workspace")
    if not isinstance(raw, str):
        return GateDecision("deny", f"{tool_name}: path argument must be a string")

    validator = PathValidator(allowed_roots=(workspace_root,), base_dir=workspace_root)
    try:
        validator.resolve_and_check(raw)
    except PathNotAllowedError as exc:
        return GateDecision("deny", f"{tool_name}: {exc.reason}")
    return GateDecision("allow", f"{tool_name} within workspace")
