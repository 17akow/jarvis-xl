"""Phase 2E — an agent-proposed L2/L3 action still prompts the owner; the agent
proposing it does NOT pre-approve it (Task 4).

Uses the L2 ``delete_file``. (L3 — claude_code — takes the identical
REQUIRE_APPROVAL path in the Policy Engine; see ``tests/unit/test_policy.py``
for the tier->decision table, and ``test_claude_code_tool.py`` for its L3
approval.)
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.agent_harness import (
    ApprovalRecorder,
    build_orchestrator,
    final_text_response,
    scripted_provider,
    tool_call_response,
)

from backend.core.interfaces import ILLMProvider
from backend.services.budget import BudgetGuard


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "doomed.txt").write_text("delete me", encoding="utf-8")
    return tmp_path


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-audit.log"


def _delete_then_finish() -> ILLMProvider:
    return scripted_provider(
        tool_call_response("delete_file", {"path": "doomed.txt"}),
        final_text_response("done"),
    )


class TestAgentProposedDeleteRequiresApproval:
    @pytest.mark.asyncio
    async def test_owner_denial_stops_the_delete(self, workspace: Path, audit_path: Path) -> None:
        orchestrator = build_orchestrator(workspace, audit_path)
        approval = ApprovalRecorder(answer=False)

        await orchestrator.run_turn(
            user_message="delete doomed.txt",
            history=[],
            provider=_delete_then_finish(),
            budget=BudgetGuard("gemini"),
            approval_callback=approval,
            on_tool_result=None,
        )

        # The owner was prompted (the agent proposing it did NOT self-approve),
        # and having denied, the file is untouched.
        assert len(approval.requests) == 1
        assert approval.requests[0].operation == "delete"
        assert (workspace / "doomed.txt").exists()

    @pytest.mark.asyncio
    async def test_owner_approval_lets_the_delete_run(
        self, workspace: Path, audit_path: Path
    ) -> None:
        orchestrator = build_orchestrator(workspace, audit_path)
        approval = ApprovalRecorder(answer=True)

        await orchestrator.run_turn(
            user_message="delete doomed.txt",
            history=[],
            provider=_delete_then_finish(),
            budget=BudgetGuard("gemini"),
            approval_callback=approval,
            on_tool_result=None,
        )

        assert len(approval.requests) == 1
        assert not (workspace / "doomed.txt").exists()
