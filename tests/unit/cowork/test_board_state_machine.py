"""The board's transition table — every legal move, and every invalid one.

COWORK_ZONE.md §5.2. The phase brief asks for "every invalid transition"
covered, so this asserts over the full 7x7 product of statuses rather
than picking a few interesting pairs: an exhaustive table test cannot go
stale when a status is added, it fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.cowork_harness import open_stack

from backend.core.interfaces import TaskSubmission
from backend.core.result import ErrorResult, Ok
from backend.managers.cowork.models import CoworkErrorCode, TaskResult, TaskStatus, TaskType
from backend.managers.cowork.zone_board import LEGAL_TRANSITIONS, can_transition

# The lifecycle exactly as §5.2 draws it. Written out here rather than
# imported from the implementation: a test that derives its expectation
# from the code under test proves only that the code equals itself.
EXPECTED_LEGAL: set[tuple[TaskStatus, TaskStatus]] = {
    (TaskStatus.CREATED, TaskStatus.QUEUED),
    (TaskStatus.QUEUED, TaskStatus.LEASED),
    (TaskStatus.LEASED, TaskStatus.RUNNING),
    (TaskStatus.LEASED, TaskStatus.QUEUED),
    (TaskStatus.LEASED, TaskStatus.FAILED),
    (TaskStatus.LEASED, TaskStatus.ESCALATED),
    (TaskStatus.RUNNING, TaskStatus.COMPLETED),
    (TaskStatus.RUNNING, TaskStatus.FAILED),
    (TaskStatus.RUNNING, TaskStatus.ESCALATED),
    (TaskStatus.RUNNING, TaskStatus.QUEUED),
    (TaskStatus.FAILED, TaskStatus.QUEUED),
}


class TestTransitionTable:
    @pytest.mark.parametrize("current", list(TaskStatus))
    @pytest.mark.parametrize("target", list(TaskStatus))
    def test_every_status_pair_matches_the_specified_lifecycle(
        self, current: TaskStatus, target: TaskStatus
    ) -> None:
        assert can_transition(current, target) is ((current, target) in EXPECTED_LEGAL)

    def test_terminal_statuses_have_no_outgoing_moves(self) -> None:
        # completed and escalated are ends of the line in this phase.
        # failed deliberately is not: it retries back to queued.
        assert LEGAL_TRANSITIONS[TaskStatus.COMPLETED] == frozenset()
        assert LEGAL_TRANSITIONS[TaskStatus.ESCALATED] == frozenset()

    def test_no_status_may_transition_to_itself(self) -> None:
        # Self-transitions would make "start an already-running task" a
        # silent no-op instead of the error it should be.
        for status in TaskStatus:
            assert not can_transition(status, status)

    def test_every_status_appears_in_the_table(self) -> None:
        # A status missing from the table would be rejected for every
        # move, which reads at runtime as a wedged task.
        assert set(LEGAL_TRANSITIONS) == set(TaskStatus)


class TestBoardEnforcesTransitions:
    async def test_completing_an_already_completed_task_is_refused(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)
            task = submitted.value

            claimed = await stack.board.claim(zone_id, "worker-1")
            assert isinstance(claimed, Ok)
            await stack.board.begin(task.id, "worker-1")
            assert isinstance(await stack.board.complete(task.id, TaskResult.ok()), Ok)

            again = await stack.board.complete(task.id, TaskResult.ok())
            assert isinstance(again, ErrorResult)
            assert again.code == CoworkErrorCode.INVALID_TRANSITION
            assert again.details["from"] == TaskStatus.COMPLETED
            assert again.details["to"] == TaskStatus.COMPLETED
        finally:
            await stack.close()

    async def test_escalating_a_completed_task_is_refused(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)
            task = submitted.value
            await stack.board.claim(zone_id, "worker-1")
            await stack.board.begin(task.id, "worker-1")
            await stack.board.complete(task.id, TaskResult.ok())

            escalated = await stack.board.escalate(task.id, "too late")
            assert isinstance(escalated, ErrorResult)
            assert escalated.code == CoworkErrorCode.INVALID_TRANSITION
        finally:
            await stack.close()

    async def test_beginning_a_queued_task_without_claiming_is_refused(
        self, tmp_path: Path
    ) -> None:
        # queued -> running is not a legal edge: a task must be leased
        # first, or two workers could run it simultaneously.
        stack = await open_stack(tmp_path)
        try:
            submitted = await stack.board.submit(
                stack.manager.zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)
            begun = await stack.board.begin(submitted.value.id, "worker-1")
            assert isinstance(begun, ErrorResult)
            assert begun.code == CoworkErrorCode.INVALID_TRANSITION
        finally:
            await stack.close()

    async def test_unknown_task_reports_not_found_not_invalid_transition(
        self, tmp_path: Path
    ) -> None:
        # Distinguishable failures: "there is no such task" and "that move
        # is illegal" call for different fixes.
        stack = await open_stack(tmp_path)
        try:
            missing = await stack.board.complete("no-such-id", TaskResult.ok())
            assert isinstance(missing, ErrorResult)
            assert missing.code == CoworkErrorCode.TASK_NOT_FOUND
        finally:
            await stack.close()

    async def test_escalation_is_terminal_and_publishes_its_reason(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)
            task = submitted.value
            await stack.board.claim(zone_id, "worker-1")
            escalated = await stack.board.escalate(task.id, "needs a human")
            assert isinstance(escalated, Ok)

            stored = await stack.board.get(task.id)
            assert stored is not None
            assert stored.status is TaskStatus.ESCALATED
            # The lease is cleared, so an escalated task is not counted
            # against its previous owner's lane.
            assert stored.lease_owner is None

            events = stack.recorder.of_type("cowork.task.escalated")
            assert len(events) == 1
            assert events[0].payload["reason"] == "needs a human"
        finally:
            await stack.close()
