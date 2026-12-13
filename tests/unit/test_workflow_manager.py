"""Workflow Manager (Phase 5): the definition/approval lifecycle, the
definition-hash binding (an edit voids approval), scheduling (interval +
daily, due detection, forward next-run), manual runs, and restart
durability. Runs against a real Database Manager + a real governed
ToolManager over a temp workspace (see ``tests/fixtures/workflow_harness``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.workflow_harness import WorkflowStack, open_stack

from backend.core.interfaces import (
    RunCeilings,
    TriggerKind,
    WorkflowDefinition,
    WorkflowStep,
    WorkflowTrigger,
)
from backend.managers.workflow_manager import (
    WorkflowManager,
    WorkflowNotApprovedError,
    WorkflowNotFoundError,
    WorkflowValidationError,
    _definition_hash,
)


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[WorkflowStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


def _read_note_def(
    *,
    name: str = "read the note",
    trigger: WorkflowTrigger | None = None,
    path: str = "note.md",
) -> WorkflowDefinition:
    """A harmless L0 workflow: read a file in the workspace."""
    return WorkflowDefinition(
        name=name,
        description="reads a workspace file",
        trigger=trigger or WorkflowTrigger(kind=TriggerKind.MANUAL),
        steps=(WorkflowStep(tool="filesystem_read", operation="read", arguments={"path": path}),),
    )


def _wf(stack: WorkflowStack) -> WorkflowManager:
    return stack.workflow


class TestValidation:
    async def test_a_workflow_needs_at_least_one_step(self, stack: WorkflowStack) -> None:
        with pytest.raises(WorkflowValidationError):
            await _wf(stack).create_workflow(
                WorkflowDefinition(
                    name="empty",
                    description="",
                    trigger=WorkflowTrigger(kind=TriggerKind.MANUAL),
                    steps=(),
                )
            )

    async def test_an_unknown_tool_is_rejected_at_creation(self, stack: WorkflowStack) -> None:
        with pytest.raises(WorkflowValidationError):
            await _wf(stack).create_workflow(
                WorkflowDefinition(
                    name="bad",
                    description="",
                    trigger=WorkflowTrigger(kind=TriggerKind.MANUAL),
                    steps=(WorkflowStep(tool="no_such_tool", operation="run", arguments={}),),
                )
            )

    async def test_an_interval_trigger_needs_a_positive_interval(
        self, stack: WorkflowStack
    ) -> None:
        with pytest.raises(WorkflowValidationError):
            await _wf(stack).create_workflow(
                _read_note_def(
                    trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=0)
                )
            )

    async def test_a_daily_trigger_needs_a_valid_time(self, stack: WorkflowStack) -> None:
        with pytest.raises(WorkflowValidationError):
            await _wf(stack).create_workflow(
                _read_note_def(trigger=WorkflowTrigger(kind=TriggerKind.DAILY, daily_at="25:00"))
            )


class TestApprovalLifecycle:
    async def test_a_new_workflow_starts_pending_approval(self, stack: WorkflowStack) -> None:
        wf = await _wf(stack).create_workflow(_read_note_def())
        assert wf.status == "pending_approval"
        assert wf.approved_hash is None
        assert not wf.is_runnable

    async def test_approval_binds_the_current_definition(self, stack: WorkflowStack) -> None:
        wf = await _wf(stack).create_workflow(_read_note_def())
        approved = await _wf(stack).approve_workflow(wf.id)
        assert approved.status == "approved"
        assert approved.approved_hash == approved.definition_hash
        assert approved.is_runnable

    async def test_an_unapproved_workflow_cannot_run(self, stack: WorkflowStack) -> None:
        wf = await _wf(stack).create_workflow(_read_note_def())
        with pytest.raises(WorkflowNotApprovedError):
            await _wf(stack).run_now(wf.id)

    async def test_run_now_missing_workflow_raises(self, stack: WorkflowStack) -> None:
        with pytest.raises(WorkflowNotFoundError):
            await _wf(stack).run_now("does-not-exist")


class TestEditVoidsApproval:
    async def test_editing_the_definition_reverts_to_needs_reapproval(
        self, stack: WorkflowStack
    ) -> None:
        wf = await _wf(stack).create_workflow(_read_note_def(path="a.md"))
        await _wf(stack).approve_workflow(wf.id)

        # Change a step target — a real definition change.
        edited = await _wf(stack).update_workflow(wf.id, _read_note_def(path="b.md"))
        assert edited.status == "needs_reapproval"
        assert not edited.is_runnable
        assert edited.approved_hash != edited.definition_hash

    async def test_an_edited_workflow_cannot_run_until_reapproved(
        self, stack: WorkflowStack
    ) -> None:
        wf = await _wf(stack).create_workflow(_read_note_def(path="a.md"))
        await _wf(stack).approve_workflow(wf.id)
        await _wf(stack).update_workflow(wf.id, _read_note_def(path="b.md"))

        with pytest.raises(WorkflowNotApprovedError):
            await _wf(stack).run_now(wf.id)

        # Re-approving the CURRENT definition makes it runnable again.
        reapproved = await _wf(stack).approve_workflow(wf.id)
        assert reapproved.is_runnable

    async def test_renaming_does_not_void_approval(self, stack: WorkflowStack) -> None:
        # Cosmetic fields (name/description) are excluded from the hash, so a
        # rename must NOT force re-approval.
        wf = await _wf(stack).create_workflow(_read_note_def(name="old name", path="a.md"))
        await _wf(stack).approve_workflow(wf.id)
        renamed = await _wf(stack).update_workflow(
            wf.id, _read_note_def(name="new name", path="a.md")
        )
        assert renamed.status == "approved"
        assert renamed.is_runnable

    def test_the_hash_covers_steps_trigger_and_ceilings_not_name(self) -> None:
        base = _read_note_def(name="one", path="a.md")
        renamed = _read_note_def(name="two", path="a.md")
        retargeted = _read_note_def(name="one", path="b.md")
        assert _definition_hash(base) == _definition_hash(renamed)  # name excluded
        assert _definition_hash(base) != _definition_hash(retargeted)  # step target included

        receiling = WorkflowDefinition(
            name="one",
            description="reads a workspace file",
            trigger=WorkflowTrigger(kind=TriggerKind.MANUAL),
            steps=base.steps,
            ceilings=RunCeilings(max_actions=1),
        )
        assert _definition_hash(base) != _definition_hash(receiling)  # ceilings included


class TestManualRun:
    async def test_run_now_executes_the_step_through_governance(self, stack: WorkflowStack) -> None:
        (stack.workspace / "note.md").write_text("hello", encoding="utf-8")
        wf = await _wf(stack).create_workflow(_read_note_def(path="note.md"))
        await _wf(stack).approve_workflow(wf.id)

        run = await _wf(stack).run_now(wf.id)
        assert run.status == "completed"
        assert run.actions_attempted == 1
        assert run.actions_succeeded == 1
        assert run.trigger == "manual"


class TestScheduling:
    async def test_interval_next_run_is_set_on_approval(self, stack: WorkflowStack) -> None:
        wf = await _wf(stack).create_workflow(
            _read_note_def(trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=60))
        )
        approved = await _wf(stack).approve_workflow(wf.id)
        assert approved.next_run_at is not None

    async def test_tick_runs_a_due_interval_workflow(self, stack: WorkflowStack) -> None:
        (stack.workspace / "note.md").write_text("hi", encoding="utf-8")
        wf = await _wf(stack).create_workflow(
            _read_note_def(trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=60))
        )
        approved = await _wf(stack).approve_workflow(wf.id)

        # Not due yet.
        assert await _wf(stack).tick(now=(approved.next_run_at or 0) - 1) == []
        # Due now.
        runs = await _wf(stack).tick(now=(approved.next_run_at or 0) + 1)
        assert len(runs) == 1
        assert runs[0].status == "completed"
        assert runs[0].trigger == "scheduled"
        assert runs[0].attended is False  # a scheduled run is unattended

    async def test_a_manual_trigger_never_fires_on_a_tick(self, stack: WorkflowStack) -> None:
        wf = await _wf(stack).create_workflow(_read_note_def())  # MANUAL
        await _wf(stack).approve_workflow(wf.id)
        assert await _wf(stack).tick(now=9_999_999_999.0) == []

    async def test_an_unapproved_due_workflow_does_not_run(self, stack: WorkflowStack) -> None:
        wf = await _wf(stack).create_workflow(
            _read_note_def(trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=1))
        )
        # Never approved. Force a due time by hand.
        await stack.db.execute("UPDATE workflows SET next_run_at = ? WHERE id = ?", (1.0, wf.id))
        runs = await _wf(stack).tick(now=10.0)
        assert runs == []

    async def test_tick_advances_next_run_forward(self, stack: WorkflowStack) -> None:
        (stack.workspace / "note.md").write_text("hi", encoding="utf-8")
        wf = await _wf(stack).create_workflow(
            _read_note_def(trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=60))
        )
        approved = await _wf(stack).approve_workflow(wf.id)
        due = (approved.next_run_at or 0) + 1
        await _wf(stack).tick(now=due)
        after = await _wf(stack).get_workflow(wf.id)
        assert after is not None
        assert after.next_run_at is not None
        assert after.next_run_at > due  # rescheduled forward, won't re-fire same tick
        assert after.last_run_at is not None


class TestRestartDurability:
    async def test_schedule_survives_a_fresh_manager_over_the_same_db(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            wf = await stack.workflow.create_workflow(
                _read_note_def(
                    trigger=WorkflowTrigger(kind=TriggerKind.INTERVAL, interval_seconds=3600)
                )
            )
            await stack.workflow.approve_workflow(wf.id)
            wf_id = wf.id
        finally:
            await stack.close()

        # "Restart": a brand-new stack over the same DB file.
        stack2 = await open_stack(tmp_path)
        try:
            reloaded = await stack2.workflow.get_workflow(wf_id)
            assert reloaded is not None
            assert reloaded.is_runnable  # approval + definition persisted
            assert reloaded.next_run_at is not None  # schedule persisted/recomputed
            listed = await stack2.workflow.list_workflows()
            assert [w.id for w in listed] == [wf_id]
        finally:
            await stack2.close()


class TestHealth:
    async def test_health_reports_scheduler_running_and_counts(self, stack: WorkflowStack) -> None:
        await _wf(stack).create_workflow(_read_note_def())
        health = await _wf(stack).health()
        assert health["status"] == "healthy"
        assert health["scheduler_running"] is True
        assert health["workflows"] == 1
