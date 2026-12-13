"""Terminal tool (Phase 2B2, Task 3) — runs an ALLOWLISTED command inside
the sandbox, in a registered workspace, with per-operation risk tiers.

Lifecycle (TOOLS.md §6), all three defense layers in ``plan()``:
  1. command policy (``backend/security/command_policy``) — allowlist +
     arg-shape + metacharacter rejection + git rules. Denials become
     ``blocked_reason`` (un-approvable). Also declares the risk tier and
     which args are filesystem paths.
  2. the 2B filesystem blocklist — each declared path arg is resolved and
     checked (credentials + workspace containment), so ``cat ~/.ssh/id_rsa``
     is refused even though ``cat`` is allowed.
  3. the sandbox (``backend/security/sandbox``) in ``execute()`` — shell=
     False, controlled cwd/env, resource limits, process-tree timeout,
     output caps.

**Git is not a second exec path.** A ``git ...`` command runs through this
exact tool; the git-specific rules (push→feature is L2, push→main is
DENIED, ``--force`` denied) live in the command policy. So "the git
capability" is just validated git commands, per TOOLS.md §11 (and stricter
— never to main).

Output redaction (TOOLS.md §28 / SECURITY.md §19) is applied by the Tool
Manager to every tool's result, so a command that prints a registered
secret can't leak it — the 2B live-bug fix covers the terminal too.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from backend.core.interfaces import ITool, ToolPlan
from backend.core.tool_exceptions import ToolExecutionError, ToolTimeoutError, ToolValidationError
from backend.security.blocklist import PathNotAllowedError, PathValidator
from backend.security.command_policy import validate_command
from backend.security.git_credentials import get_push_credential, run_git_push
from backend.security.sandbox import run_sandboxed
from backend.security.workspaces import UnknownWorkspaceError, allowed_roots, resolve_workspace

_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class _TerminalParams:
    argv: tuple[str, ...]
    cwd: Path
    workspace: str


class TerminalTool(ITool):
    """Run an allowlisted command in a registered workspace.

    ``allow_push_credentials`` (2D, Task 1): when True, a validated
    ``git push`` runs through the credential-aware executor
    (``run_git_push``) with the workspace's *scoped* keychain credential —
    this is JARVIS's own owner-approved push path. When False (the
    default, and what the Claude Code MCP session uses), ``git push`` runs
    in the ordinary secret-free sandbox, so it cannot authenticate to a
    real remote: Claude Code can never push on the owner's behalf. Either
    way the command policy has already refused ``--force`` and any push to
    ``main``/``master``.
    """

    _OPERATIONS = frozenset({"run"})

    def __init__(
        self,
        *,
        allow_push_credentials: bool = False,
        workspace_scope: tuple[str, Path] | None = None,
    ) -> None:
        self._allow_push_credentials = allow_push_credentials
        # (name, root): when set, this tool is jailed to a SINGLE workspace
        # — used by the Claude Code MCP session so path containment is the
        # session's one workspace, not every registered root. When None
        # (the default) the tool uses the global workspace registry.
        self._workspace_scope = workspace_scope

    @property
    def name(self) -> str:
        return "terminal"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} (supported: ['run'])."
            )
        workspace = arguments.get("workspace")
        command = arguments.get("command")
        if not isinstance(workspace, str) or workspace == "":
            raise ToolValidationError("Argument 'workspace' is required (a registered name).")
        if not isinstance(command, str) or command == "":
            raise ToolValidationError("Argument 'command' is required (a non-empty string).")

        if self._workspace_scope is not None:
            scope_name, scope_root = self._workspace_scope
            if workspace != scope_name:
                raise ToolValidationError(
                    f"This session is scoped to workspace {scope_name!r}, not {workspace!r}."
                )
            cwd = scope_root.resolve()
            roots: tuple[Path, ...] = (cwd,)
        else:
            try:
                cwd = resolve_workspace(workspace)
            except UnknownWorkspaceError as exc:
                raise ToolValidationError(str(exc)) from exc
            roots = allowed_roots()

        # Layer 1: command policy (pure). May raise ToolValidationError for
        # structurally unusable input, or return a blocked_reason.
        cv = validate_command(command)
        blocked_reason = cv.blocked_reason

        # Layer 2: resolve each declared path arg against the credential
        # blocklist + workspace containment (I/O). First failure wins.
        if blocked_reason is None:
            validator = PathValidator(allowed_roots=roots, base_dir=cwd)
            for path_arg in cv.path_args:
                try:
                    validator.resolve_and_check(path_arg)
                except PathNotAllowedError as exc:
                    blocked_reason = f"{path_arg!r}: {exc.reason}"
                    break

        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=cv.tier,
            required_permissions=("terminal.execute",),
            audit_target=f"[{workspace}] {command}",
            blocked_reason=blocked_reason,
            params=_TerminalParams(argv=cv.argv, cwd=cwd, workspace=workspace),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_TerminalParams, plan.params)
        if self._is_git_push(params.argv) and self._allow_push_credentials:
            return await self._execute_push(params)
        return await self._execute_sandboxed(params)

    @staticmethod
    def _is_git_push(argv: tuple[str, ...]) -> bool:
        return len(argv) >= 2 and argv[0] == "git" and argv[1] == "push"

    async def _execute_sandboxed(self, params: _TerminalParams) -> dict[str, Any]:
        try:
            result = await run_sandboxed(
                params.argv, cwd=params.cwd, timeout_seconds=_TIMEOUT_SECONDS
            )
        except FileNotFoundError as exc:
            # Allowlisted but not installed / not on the scoped PATH.
            raise ToolExecutionError("Program not found on the sandbox PATH.") from exc

        if result.timed_out:
            raise ToolTimeoutError(
                f"Command exceeded the {_TIMEOUT_SECONDS:.0f}s limit and was killed."
            )

        return {
            "argv": list(params.argv),
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "output_truncated": result.output_truncated,
        }

    async def _execute_push(self, params: _TerminalParams) -> dict[str, Any]:
        # The command policy already vetted this push (feature branch only,
        # no --force, never main/master). Here we only add the scoped,
        # per-repo credential — never the owner's general key.
        credential = get_push_credential(params.workspace)
        result = await run_git_push(params.argv, cwd=params.cwd, credential=credential)
        if result.timed_out:
            raise ToolTimeoutError("git push exceeded its time limit and was killed.")
        return {
            "argv": list(params.argv),
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "output_truncated": False,
            "credentialed": credential is not None,
        }
