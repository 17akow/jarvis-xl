"""The Claude Code tool (Phase 2D, Task 5) — the single highest-risk tool.

Tier **L3** (the highest): the Tool Manager requires explicit owner
approval before the whole session even starts. On approval it issues a
scoped **session grant**, then drives Claude Code headless under Model
B-mcp/hybrid (see ``backend/claude_code/``): every action Claude Code
takes is governed — native mutators denied by the gate hook and forced
through the JARVIS MCP tools, which run via the same ToolManager +
command policy + sandbox + hash-chained audit as the terminal tool;
native reads are path-jailed to the session workspace.

It returns a STRUCTURED summary (files changed, commands run, a short
final message) — never raw unbounded output — which the Tool Manager
redacts. It does NOT push: the owner reviews the result and, as a
separate explicit step, approves a feature-branch push (the terminal
tool's git rules + the scoped credential). JARVIS never merges to main,
never pushes to main, never force-pushes, and never acts on an
irreversible outward action without a fresh request-bound approval — none
of which a session grant can relax.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from backend.claude_code.runner import ClaudeCodeRunner, ClaudeRunConfig
from backend.claude_code.session_grant import GrantCeilings, GrantStore
from backend.core.interfaces import ITool, RiskTier, ToolPlan
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.security.audit import AuditLog
from backend.security.workspaces import UnknownWorkspaceError, resolve_workspace

# The whole-session wall clock (the tool's own backstop, independent of
# the grant's wall-clock ceiling). Kept generous — a real fix can take a
# while — but finite, and enforced by a process-tree kill in the runner.
_SESSION_TIMEOUT_SECONDS = 900.0

_MAX_SUMMARY_CHARS = 4000


@dataclass(frozen=True, slots=True)
class _ClaudeCodeParams:
    workspace_name: str
    workspace_root: Path
    task: str


class ClaudeCodeTool(ITool):
    """Run Claude Code on a registered workspace, fully governed."""

    _OPERATIONS = frozenset({"run"})

    def __init__(
        self,
        *,
        runner: ClaudeCodeRunner,
        audit_log: AuditLog,
        audit_path: Path,
        grant_file: Path,
        ceilings: GrantCeilings | None = None,
        timeout_seconds: float = _SESSION_TIMEOUT_SECONDS,
    ) -> None:
        self._runner = runner
        self._audit = audit_log
        # The subprocesses (hook, MCP server) must append to this SAME
        # chained log, so the tool passes the path to the runner.
        self._audit_path_value = audit_path
        self._grant_file = grant_file
        self._ceilings = ceilings or GrantCeilings()
        self._timeout = timeout_seconds

    @property
    def name(self) -> str:
        return "claude_code"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['run'])."
            )
        workspace = arguments.get("workspace")
        task = arguments.get("task")
        if not isinstance(workspace, str) or workspace == "":
            raise ToolValidationError("Argument 'workspace' is required (a registered name).")
        if not isinstance(task, str) or task == "":
            raise ToolValidationError("Argument 'task' is required (a non-empty description).")

        try:
            root = resolve_workspace(workspace)
        except UnknownWorkspaceError as exc:
            raise ToolValidationError(str(exc)) from exc

        return ToolPlan(
            tool=self.name,
            operation=operation,
            # L3: the whole session requires explicit owner approval before
            # it starts (SECURITY.md §10; the tier model, flagged as a
            # deviation in the report).
            tier=RiskTier.L3_SENSITIVE,
            required_permissions=("claude_code.run",),
            audit_target=f"[{workspace}] claude code: {task}",
            blocked_reason=None,
            params=_ClaudeCodeParams(workspace_name=workspace, workspace_root=root, task=task),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_ClaudeCodeParams, plan.params)

        # Approval already granted (L3). Issue the scoped, bounded session
        # grant that governs the run's L2 actions.
        grant_store = GrantStore(self._grant_file, self._audit)
        grant = grant_store.issue(
            workspace=params.workspace_name,
            root=params.workspace_root,
            ceilings=self._ceilings,
        )

        try:
            result = await self._runner.run(
                ClaudeRunConfig(
                    workspace_name=params.workspace_name,
                    workspace_root=params.workspace_root,
                    task=params.task,
                    grant_file=self._grant_file,
                    audit_path=self._audit_path_value,
                    timeout_seconds=self._timeout,
                )
            )
        except Exception as exc:
            # Any runner failure is a clean tool error, not a crash.
            raise ToolExecutionError("Claude Code run failed to start or complete.") from exc
        finally:
            # The grant is single-session: revoke it so a leftover grant
            # file can never authorize a later action.
            grant_store.revoke()

        return {
            "workspace": params.workspace_name,
            "task": params.task,
            "grant_id": grant.grant_id,
            "files_changed": sorted(set(result.files_changed)),
            "commands_run": result.commands_run,
            "action_count": result.action_count,
            "timed_out": result.timed_out,
            "exit_code": result.exit_code,
            "summary": result.summary[:_MAX_SUMMARY_CHARS],
        }
