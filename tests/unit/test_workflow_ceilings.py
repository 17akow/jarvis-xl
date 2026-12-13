"""Phase 5 run ceilings: a runaway workflow stops ITSELF, cleanly and
audibly. The ``_RunLimiter`` mechanism is unit-tested for all three bounds
(action count, wall-clock, token/cost — the same three-way bound as Phase
2D's ``GrantCeilings``); the action ceiling is also proven end-to-end
stopping a real run and raising a visible notification.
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
from backend.managers.workflow_manager import _RunLimiter


class _FakeClock:
    """A controllable monotonic clock for deterministic wall-clock tests."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class TestRunLimiter:
    def test_action_ceiling_trips_after_max_actions(self) -> None:
        limiter = _RunLimiter(RunCeilings(max_actions=2, wall_clock_seconds=1e9, max_tokens=1e9))
        assert limiter.check() is None
        limiter.consume()
        assert limiter.check() is None
        limiter.consume()
        # Two actions used, ceiling is 2 -> the third is refused.
        assert limiter.check() == "action-count ceiling exceeded"

    def test_wall_clock_ceiling_trips_when_time_passes(self) -> None:
        clock = _FakeClock()
        limiter = _RunLimiter(
            RunCeilings(max_actions=1000, wall_clock_seconds=10.0, max_tokens=1_000_000),
            monotonic=clock,
        )
        clock.t = 5.0
        assert limiter.check() is None
        clock.t = 11.0
        assert limiter.check() == "wall-clock ceiling exceeded"

    def test_token_ceiling_trips_when_cost_would_exceed(self) -> None:
        limiter = _RunLimiter(RunCeilings(max_actions=1000, wall_clock_seconds=1e9, max_tokens=10))
        assert limiter.check(cost_tokens=10) is None
        limiter.consume(cost_tokens=10)
        # 10 already used; the next step costing 1 would exceed the ceiling.
        assert limiter.check(cost_tokens=1) == "token/cost ceiling exceeded"


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[WorkflowStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


class TestActionCeilingStopsARealRun:
    async def test_a_run_with_more_steps_than_the_ceiling_stops_and_notifies(
        self, stack: WorkflowStack
    ) -> None:
        # Three harmless L1 writes, but a ceiling of 2 actions.
        steps = tuple(
            WorkflowStep(
                tool="filesystem_write",
                operation="write",
                arguments={"path": f"out_{i}.txt", "content": "x"},
            )
            for i in range(3)
        )
        wf = await stack.workflow.create_workflow(
            WorkflowDefinition(
                name="runaway",
                description="more steps than the ceiling allows",
                trigger=WorkflowTrigger(kind=TriggerKind.MANUAL),
                steps=steps,
                ceilings=RunCeilings(max_actions=2, wall_clock_seconds=300.0, max_tokens=100_000),
            )
        )
        await stack.workflow.approve_workflow(wf.id)

        run = await stack.workflow.run_now(wf.id)

        assert run.status == "stopped_ceiling"
        assert run.actions_succeeded == 2  # two ran, the third was stopped
        assert (stack.workspace / "out_0.txt").exists()
        assert (stack.workspace / "out_1.txt").exists()
        assert not (stack.workspace / "out_2.txt").exists()  # never reached

        pending = await stack.workflow.pending_notifications()
        assert any(n.kind == "ceiling" and n.workflow_id == wf.id for n in pending)
