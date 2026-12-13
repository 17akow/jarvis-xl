"""Tool Manager — the one component allowed to execute a tool (TOOLS.md
§5). Every tool call funnels through ``invoke()``; nothing else in the
codebase ever calls ``ITool.execute()``.

It implements the TOOLS.md §6 lifecycle as the enforcement choke point:

    look up tool
      -> plan()            (validate input + resolve + classify + blocklist)
      -> Policy Engine     (ALLOW / REQUIRE_APPROVAL / DENY — decides only)
      -> approval wait     (only if REQUIRE_APPROVAL; fail-secure)
      -> audit record      (EVERY path, including refusals)
      -> execute()         (only if allowed/approved)
      -> normalize output  (TOOLS.md §23 envelope)

Design mirrors 2A2's router/dispatch split and this phase's policy/
execute split: ``backend.security.policy`` *decides*, this manager
*dispatches*. The manager never re-implements the decision, and the
policy never touches a tool.

Transport-agnostic (ARCHITECTURE.md §4 — a Manager must not depend on
the API layer above it): approval is delegated to an injected
``ToolApprovalCallback``, so this module imports no WebSocket/FastAPI
type. The route supplies the callback (wired to the shared approval
primitive in ``backend/api/approval.py``). If no callback is supplied,
a REQUIRE_APPROVAL operation is refused — fail secure (SECURITY.md §2).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from typing import Any

from backend.core.interfaces import IManager, ITool, ToolApprovalCallback, ToolApprovalRequest
from backend.core.logging import redact_secrets
from backend.core.tool_exceptions import ToolError, ToolValidationError
from backend.security.audit import AuditEntry, AuditLog
from backend.security.policy import PolicyAction, decide

logger = logging.getLogger(__name__)


class ToolManager(IManager):
    """Registers tools and is the sole executor of them."""

    def __init__(self, tools: dict[str, ITool], audit_log: AuditLog) -> None:
        self._tools = tools
        self._audit = audit_log

    def is_registered(self, tool_name: str) -> bool:
        """Whether a tool name is registered. Read-only introspection used
        by the Workflow Manager to reject a workflow that names a tool that
        doesn't exist AT CREATION time (fail early) — it grants no new
        authority: execution still goes through ``invoke``, which
        re-validates everything regardless.
        """
        return tool_name in self._tools

    # ------------------------------------------------------------------
    # IManager lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        logger.info(
            "tool manager initialized",
            extra={"event": "ToolManagerInitialized", "tools": sorted(self._tools)},
        )

    async def shutdown(self) -> None:
        return None

    async def health(self) -> dict[str, Any]:
        return {"status": "healthy", "tools": sorted(self._tools)}

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        return {"registered_tools": sorted(self._tools)}

    # ------------------------------------------------------------------
    # The one execution path
    # ------------------------------------------------------------------

    async def invoke(
        self,
        tool_name: str,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        approval_callback: ToolApprovalCallback | None = None,
    ) -> dict[str, Any]:
        """Run one tool operation through the full governance lifecycle.

        Always returns a TOOLS.md §23 envelope (never raises to the
        caller — "Errors never crash the application", §22). Always writes
        exactly one audit record.
        """
        started = time.monotonic()

        tool = self._tools.get(tool_name)
        if tool is None:
            # No audit record: an unknown tool never became a privileged
            # action — there is nothing that ran or was refused to run.
            return _error_envelope(tool_name, "ValidationError", f"Unknown tool: {tool_name!r}.")

        try:
            plan = tool.plan(operation, arguments)
        except ToolValidationError as exc:
            self._record(tool_name, operation, "denied", "refused", "-", str(exc), (), started)
            return _error_envelope(tool_name, exc.error_type, str(exc))

        decision = decide(tier=plan.tier, blocked_reason=plan.blocked_reason)

        if decision.action is PolicyAction.DENY:
            # blocked_reason set => a hard-blocklist denial (cannot be
            # approved, by construction — policy never returns
            # REQUIRE_APPROVAL for a blocked plan). Recorded distinctly.
            audit_decision = "blocked" if plan.blocked_reason is not None else "denied"
            self._record(
                tool_name,
                operation,
                audit_decision,
                "refused",
                plan.audit_target,
                decision.reason,
                plan.required_permissions,
                started,
            )
            return _error_envelope(tool_name, "PermissionError", decision.reason)

        if decision.action is PolicyAction.REQUIRE_APPROVAL:
            approved = await self._await_approval(
                tool_name, operation, plan.audit_target, decision.reason, approval_callback
            )
            if not approved:
                self._record(
                    tool_name,
                    operation,
                    "denied",
                    "refused",
                    plan.audit_target,
                    "approval not granted",
                    plan.required_permissions,
                    started,
                )
                return _error_envelope(
                    tool_name,
                    "PermissionError",
                    f"Operation '{operation}' was not approved.",
                )
            final_decision = "approved"
        else:
            final_decision = "allow"

        # Cleared to run.
        try:
            exec_started = time.monotonic()
            result = await tool.execute(plan)
            exec_ms = (time.monotonic() - exec_started) * 1000.0
        except ToolError as exc:
            self._record(
                tool_name,
                operation,
                final_decision,
                "error",
                plan.audit_target,
                str(exc),
                plan.required_permissions,
                started,
            )
            return _error_envelope(tool_name, exc.error_type, str(exc))
        except Exception:
            # Unexpected failure: log the detail internally, but return a
            # generic message — never leak an internal stack trace or path
            # to the caller (SECURITY.md §19).
            logger.exception(
                "unexpected tool failure", extra={"event": "ToolUnexpectedError", "tool": tool_name}
            )
            self._record(
                tool_name,
                operation,
                final_decision,
                "error",
                plan.audit_target,
                "internal error",
                plan.required_permissions,
                started,
            )
            return _error_envelope(tool_name, "InternalError", "An internal error occurred.")

        self._record(
            tool_name,
            operation,
            final_decision,
            "success",
            plan.audit_target,
            decision.reason,
            plan.required_permissions,
            started,
        )
        return {
            "status": "success",
            "tool": tool_name,
            # Output validation (SECURITY.md §19): a registered secret must
            # never leave the system, not even via a tool that legitimately
            # read a workspace file which happened to contain it. Found live
            # during the 2B bug hunt: read output reached the WS un-redacted
            # (the audit log was already redacted, the tool_result was not).
            "result": _redact(result),
            "execution_time_ms": round(exec_ms),
        }

    async def _await_approval(
        self,
        tool_name: str,
        operation: str,
        target: str,
        reason: str,
        approval_callback: ToolApprovalCallback | None,
    ) -> bool:
        if approval_callback is None:
            # No interactive channel to ask on => cannot obtain a "yes"
            # => do not run it (fail secure).
            return False
        request = ToolApprovalRequest(
            tool=tool_name, operation=operation, target=target, reason=reason
        )
        return await approval_callback(request)

    def _record(
        self,
        tool: str,
        operation: str,
        decision: str,
        outcome: str,
        target: str,
        reason: str,
        permissions: tuple[str, ...],
        started: float,
    ) -> None:
        self._audit.record(
            AuditEntry(
                tool=tool,
                operation=operation,
                decision=decision,  # type: ignore[arg-type]
                outcome=outcome,  # type: ignore[arg-type]
                target=target,
                reason=reason,
                duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                permissions=permissions,
            )
        )


def _error_envelope(tool: str, error_type: str, message: str) -> dict[str, Any]:
    """The TOOLS.md §23 failure shape."""
    return {"status": "error", "tool": tool, "error": {"type": error_type, "message": message}}


def _redact(result: dict[str, Any]) -> dict[str, Any]:
    """Strip any registered secret from a tool's result payload. Tool
    results are JSON-serializable by contract (they cross the WS as JSON),
    so a serialize -> redact -> parse round trip is safe and lossless, and
    catches a secret wherever it sits in the structure.
    """
    redacted: dict[str, Any] = json.loads(redact_secrets(json.dumps(result, default=str)))
    return redacted
