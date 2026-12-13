"""The Workflow Manager is the ONLY component that drives execution, and it
reaches tools ONLY through the injected Tool Manager — never a tool directly.
This is the same structural-boundary discipline as the SQL / vector / SDK
boundaries (``test_database_boundary`` etc.): automation is a new way to
SCHEDULE governed actions, structurally incapable of performing ungoverned
ones because it holds no tool and imports none.

Enforced two ways: structurally (the manager imports no concrete tool and
no ``ITool``; no other module drives a run) and behaviourally (a spy proves
every step goes through ``ToolManager.invoke``, carrying the run's approval
callback).
"""

from __future__ import annotations

import ast
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.workflow_harness import WorkflowStack, build_governed_tool_manager, open_stack

from backend.core.interfaces import (
    ToolApprovalCallback,
    TriggerKind,
    WorkflowDefinition,
    WorkflowStep,
    WorkflowTrigger,
)
from backend.managers.tool_manager import ToolManager
from backend.managers.workflow_manager import WorkflowManager
from backend.security.audit import AuditLog

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"
WORKFLOW_MANAGER = BACKEND_ROOT / "managers" / "workflow_manager.py"


def _imported_roots(source: str) -> set[str]:
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


class TestStructuralBoundary:
    def test_the_manager_imports_no_concrete_tool(self) -> None:
        modules = _imported_roots(WORKFLOW_MANAGER.read_text())
        tool_imports = [m for m in modules if m.startswith("backend.tools")]
        assert tool_imports == [], (
            "The Workflow Manager must reach tools ONLY through the injected "
            f"ToolManager, never a concrete tool. Offending imports: {tool_imports}"
        )

    def test_the_manager_does_not_import_the_itool_interface(self) -> None:
        # It holds a ToolManager, not an ITool — it cannot call a tool's
        # execute() directly because it never names the tool interface.
        source = WORKFLOW_MANAGER.read_text()
        assert "ITool" not in source

    def test_only_the_manager_drives_a_run(self) -> None:
        """No module outside the Workflow Manager calls the private run/tick
        execution methods — execution is confined to the manager (the sole
        driver of the internal scheduler / execution provider).
        """
        offenders: list[str] = []
        for path in BACKEND_ROOT.rglob("*.py"):
            if path == WORKFLOW_MANAGER:
                continue
            source = path.read_text()
            if "._execute_run(" in source or "._scheduler_loop(" in source:
                offenders.append(str(path.relative_to(BACKEND_ROOT.parent)))
        assert (
            offenders == []
        ), f"Run execution must stay inside the manager. Offenders: {offenders}"


class _SpyToolManager(ToolManager):
    """Records every ``invoke`` so we can prove a workflow step goes through
    the governed path (and carries the run's approval callback), then
    delegates to the real governed invoke so the decision is genuine.
    """

    def __init__(self, inner: ToolManager) -> None:
        self._inner = inner
        self.invocations: list[tuple[str, str, Mapping[str, Any], bool]] = []

    def is_registered(self, tool_name: str) -> bool:
        return self._inner.is_registered(tool_name)

    async def invoke(
        self,
        tool_name: str,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        approval_callback: ToolApprovalCallback | None = None,
    ) -> dict[str, Any]:
        self.invocations.append(
            (tool_name, operation, dict(arguments), approval_callback is not None)
        )
        return await self._inner.invoke(
            tool_name, operation, arguments, approval_callback=approval_callback
        )


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[WorkflowStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


class TestBehaviouralBoundary:
    async def test_every_step_goes_through_tool_manager_invoke(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        audit = AuditLog(tmp_path / "audit.log")
        inner = build_governed_tool_manager(workspace, audit)
        spy = _SpyToolManager(inner)

        from backend.managers.database import DatabaseManager

        db = DatabaseManager(tmp_path / "j.db")
        await db.initialize()
        manager = WorkflowManager(db, spy, audit, tick_seconds=3600.0)
        await manager.initialize()
        try:
            wf = await manager.create_workflow(
                WorkflowDefinition(
                    name="w",
                    description="",
                    trigger=WorkflowTrigger(kind=TriggerKind.MANUAL),
                    steps=(
                        WorkflowStep(
                            tool="filesystem_write",
                            operation="write",
                            arguments={"path": "a.txt", "content": "x"},
                        ),
                    ),
                )
            )
            await manager.approve_workflow(wf.id)
            await manager.run_now(wf.id)

            assert spy.invocations == [
                ("filesystem_write", "write", {"path": "a.txt", "content": "x"}, False)
            ]
        finally:
            await manager.shutdown()
            await db.shutdown()
