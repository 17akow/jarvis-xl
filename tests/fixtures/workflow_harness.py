"""Shared harness for Phase 5 workflow tests — a real Database Manager +
a real, fully-governed ToolManager (filesystem read/write jailed to a temp
workspace + terminal) + the Workflow Manager, over a temp dir, sharing ONE
HMAC-keyed audit log.

The whole point of the phase is that a SCHEDULED action goes through the
exact same governance as a manual one, so nothing about the decision path
is mocked here: the real Policy Engine, the real hard blocklist, the real
command allowlist. Only the clock is controlled (via ``tick(now=...)``) so
scheduling is deterministic without waiting on wall time.

Excluded from mypy --strict like the rest of tests/fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from backend.managers.database import DatabaseManager
from backend.managers.tool_manager import ToolManager
from backend.managers.workflow_manager import WorkflowManager
from backend.security.audit import AuditLog
from backend.security.blocklist import PathValidator
from backend.tools.filesystem import FilesystemReadTool, FilesystemWriteTool
from backend.tools.terminal import TerminalTool

# The single workspace name the harness's terminal tool is scoped to.
WORKSPACE_NAME = "test"

# A fixed key so the audit chain is HMAC-keyed (Phase 2D) and the
# reconstruct-and-verify test exercises the real keyed verification path.
AUDIT_KEY = b"phase5-test-audit-key-0123456789"


@dataclass
class WorkflowStack:
    db: DatabaseManager
    tools: ToolManager
    workflow: WorkflowManager
    audit: AuditLog
    workspace: Path
    audit_path: Path

    async def close(self) -> None:
        await self.workflow.shutdown()
        await self.db.shutdown()


def build_governed_tool_manager(workspace: Path, audit: AuditLog) -> ToolManager:
    """A real ToolManager governing a temp workspace: filesystem read/write
    (jailed to ``workspace``) and terminal (scoped to the same workspace).
    The hard credential blocklist is NOT injectable and applies regardless —
    exactly as in production.
    """
    validator = PathValidator(allowed_roots=(workspace,), base_dir=workspace)
    tools = {
        t.name: t
        for t in (
            FilesystemReadTool(validator),
            FilesystemWriteTool(validator),
            TerminalTool(workspace_scope=(WORKSPACE_NAME, workspace)),
        )
    }
    return ToolManager(tools=tools, audit_log=audit)


async def open_stack(
    tmp_path: Path, *, tick_seconds: float = 3600.0, start_scheduler: bool = True
) -> WorkflowStack:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    audit_path = tmp_path / "audit.log"
    audit = AuditLog(audit_path, hmac_key=AUDIT_KEY)
    db = DatabaseManager(tmp_path / "jarvis.db")
    await db.initialize()
    tools = build_governed_tool_manager(workspace, audit)
    # A large default tick keeps the background loop from firing mid-test;
    # scheduling is driven deterministically via ``workflow.tick(now=...)``.
    workflow = WorkflowManager(db, tools, audit, tick_seconds=tick_seconds)
    if start_scheduler:
        await workflow.initialize()
    return WorkflowStack(
        db=db,
        tools=tools,
        workflow=workflow,
        audit=audit,
        workspace=workspace,
        audit_path=audit_path,
    )
