"""Phase 5 audit trail: an unattended run is marked distinguishably, the
owner can reconstruct an ENTIRE overnight run from the audit log alone (via
its per-run correlation id), and the HMAC hash chain stays intact across the
workflow entries and the per-step tool entries it brackets.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.workflow_harness import AUDIT_KEY, WorkflowStack, open_stack

from backend.core.interfaces import (
    TriggerKind,
    WorkflowDefinition,
    WorkflowStep,
    WorkflowTrigger,
)
from backend.security.audit import verify_audit_chain


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[WorkflowStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


def _audit_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


async def _run_a_scheduled_workflow(stack: WorkflowStack) -> str:
    """Create + approve + fire (via a due tick) a harmless L1 write workflow.
    Returns the run's correlation id.
    """
    wf = await stack.workflow.create_workflow(
        WorkflowDefinition(
            name="nightly report",
            description="writes a small report",
            trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=60),
            steps=(
                WorkflowStep(
                    tool="filesystem_write",
                    operation="write",
                    arguments={"path": "report.txt", "content": "done"},
                ),
            ),
        )
    )
    approved = await stack.workflow.approve_workflow(wf.id)
    runs = await stack.workflow.tick(now=(approved.next_run_at or 0) + 1)
    assert len(runs) == 1
    assert runs[0].trigger == "scheduled"
    return runs[0].correlation_id


class TestUnattendedRunIsDistinguishable:
    async def test_the_run_is_marked_unattended_in_the_audit_log(
        self, stack: WorkflowStack
    ) -> None:
        corr = await _run_a_scheduled_workflow(stack)
        lines = _audit_lines(stack.audit_path)
        run_entries = [
            entry
            for entry in lines
            if entry.get("component") == "WorkflowManager" and entry.get("correlation_id") == corr
        ]
        assert run_entries, "the workflow run must be audited under WorkflowManager"
        assert any(
            entry["operation"] == "run.start" and "unattended" in str(entry["reason"])
            for entry in run_entries
        ), "a scheduled run must be marked 'unattended'"


class TestReconstructAnOvernightRun:
    async def test_the_whole_run_is_reconstructable_from_the_correlation_id(
        self, stack: WorkflowStack
    ) -> None:
        corr = await _run_a_scheduled_workflow(stack)
        lines = _audit_lines(stack.audit_path)
        # Everything that happened during this run shares its correlation id —
        # the manager's start/end AND the per-step Tool Manager entry.
        run_slice = [entry for entry in lines if entry.get("correlation_id") == corr]

        operations = [entry["operation"] for entry in run_slice]
        components = {entry["component"] for entry in run_slice}
        assert "run.start" in operations
        assert "run.end" in operations
        # The governed step itself is in the same slice, via the Tool Manager —
        # proving the action ran through the SAME governed path, tied to the run.
        assert any(entry.get("tool") == "filesystem_write" for entry in run_slice)
        assert components == {"WorkflowManager", "ToolManager"}


class TestChainIntegrity:
    async def test_the_hmac_chain_covers_workflow_and_step_entries(
        self, stack: WorkflowStack
    ) -> None:
        await _run_a_scheduled_workflow(stack)
        result = verify_audit_chain(stack.audit_path, hmac_key=AUDIT_KEY)
        assert result.intact
        assert result.records_checked > 0

    async def test_verifying_without_the_key_fails(self, stack: WorkflowStack) -> None:
        """The keyed chain is not verifiable without the key — the point of
        the 2D HMAC upgrade, reconfirmed for workflow entries.
        """
        await _run_a_scheduled_workflow(stack)
        assert not verify_audit_chain(stack.audit_path, hmac_key=b"wrong-key").intact
