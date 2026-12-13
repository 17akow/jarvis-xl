"""Phase 2E — the reason/act loop is bounded (Task 2 / Task 4).

Two independent runaway backstops:
  * a hard iteration ceiling — a clean HALTED stop, reported to the owner;
  * the per-provider budget guard, checked before EVERY iteration, so a loop
    that never converges trips the breaker (2A2's guard now covers the whole
    loop, not a single call).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.agent_harness import build_orchestrator, tool_call_response
from tests.fixtures.fake_provider import FakeProvider

from backend.agents.base import AgentOutcomeKind
from backend.services.budget import BudgetExceededError, BudgetGuard


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "keep.txt").write_text("data", encoding="utf-8")
    return tmp_path


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-audit.log"


class TestIterationCeiling:
    @pytest.mark.asyncio
    async def test_a_model_that_never_stops_is_halted_cleanly(
        self, workspace: Path, audit_path: Path
    ) -> None:
        # The model proposes the same (allowed, L0) read forever, never a final
        # answer. Bounded at 3 iterations.
        orchestrator = build_orchestrator(workspace, audit_path, max_iterations=3)
        provider = FakeProvider(
            always_tool_call=tool_call_response("read_file", {"path": "keep.txt"})
        )

        outcome = await orchestrator.run_turn(
            user_message="loop forever",
            history=[],
            provider=provider,
            budget=BudgetGuard("gemini"),
            approval_callback=_always_approve,
            on_tool_result=None,
        )

        assert outcome.kind is AgentOutcomeKind.HALTED
        assert outcome.iterations == 3
        # Exactly the ceiling number of tool calls ran — no more.
        assert len(outcome.invocations) == 3
        assert "stopped" in outcome.text.lower()


class TestBudgetCoversTheWholeLoop:
    @pytest.mark.asyncio
    async def test_a_runaway_loop_trips_the_budget_breaker(
        self, workspace: Path, audit_path: Path
    ) -> None:
        # Claude's rolling-minute request limit is tight (5). With a high
        # iteration ceiling, the budget — checked before each LLM call — is what
        # stops the runaway first, by raising out of the loop.
        limit = BudgetGuard("claude")
        orchestrator = build_orchestrator(workspace, audit_path, max_iterations=100)
        provider = FakeProvider(
            always_tool_call=tool_call_response("read_file", {"path": "keep.txt"})
        )

        with pytest.raises(BudgetExceededError):
            await orchestrator.run_turn(
                user_message="loop forever",
                history=[],
                provider=provider,
                budget=limit,
                approval_callback=_always_approve,
                on_tool_result=None,
            )


async def _always_approve(_req: object) -> bool:
    return True
