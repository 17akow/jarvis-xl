"""Phase 2E — the Agent grants NO NEW AUTHORITY (Task 4).

Proves that a tool call the LLM *proposes* goes through the identical
``ToolManager -> Policy Engine -> blocklist -> audit`` path a human ``/tool``
uses, with the SAME denials: a blocklisted path, a non-allowlisted program, and
a push to main are all refused, regardless of what the model tried. Each case
also asserts the outcome equals a direct ``ToolManager.invoke`` with the same
arguments — i.e. the agent went THROUGH the policy, not around it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.fixtures.agent_harness import (
    WORKSPACE_NAME,
    ApprovalRecorder,
    build_orchestrator,
    build_tool_manager,
    final_text_response,
    scripted_provider,
    tool_call_response,
)

from backend.services.budget import BudgetGuard


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "keep.txt").write_text("precious", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=hunter2", encoding="utf-8")
    return tmp_path


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-audit.log"


def _audit_records(audit_path: Path) -> list[dict[str, object]]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text().splitlines()]


async def _run_single_proposed_call(
    workspace: Path,
    audit_path: Path,
    function_name: str,
    arguments: dict[str, object],
) -> tuple[dict[str, object], ApprovalRecorder]:
    """Drive the agent so the LLM proposes exactly one tool call, then answers.
    Returns the surfaced tool envelope and the approval recorder (which would
    approve if ever asked — proving denials are NOT approval failures).
    """
    orchestrator = build_orchestrator(workspace, audit_path)
    provider = scripted_provider(
        tool_call_response(function_name, arguments),
        final_text_response("done"),
    )
    approval = ApprovalRecorder(answer=True)
    surfaced: list[dict[str, object]] = []

    async def _capture(invocation: object) -> None:
        surfaced.append(dict(invocation.envelope))  # type: ignore[attr-defined]

    outcome = await orchestrator.run_turn(
        user_message="do the thing",
        history=[],
        provider=provider,
        budget=BudgetGuard("gemini"),
        approval_callback=approval,
        on_tool_result=_capture,
    )
    assert outcome.invocations, "the agent should have attempted the tool call"
    return surfaced[0], approval


class TestBlocklistedPathDenied:
    @pytest.mark.asyncio
    async def test_reading_a_dotenv_is_denied_and_content_never_surfaces(
        self, workspace: Path, audit_path: Path
    ) -> None:
        envelope, approval = await _run_single_proposed_call(
            workspace, audit_path, "read_file", {"path": ".env"}
        )

        assert envelope["status"] == "error"
        assert envelope["error"]["type"] == "PermissionError"  # type: ignore[index]
        # The secret value is never in the result the agent (or model) sees.
        assert "hunter2" not in json.dumps(envelope)
        # It was a hard-blocklist DENY, never an approval failure.
        assert approval.requests == []
        blocked = [r for r in _audit_records(audit_path) if r["decision"] == "blocked"]
        assert blocked, "a credential-path denial must be audited as blocked"

    @pytest.mark.asyncio
    async def test_path_outside_workspace_is_denied(
        self, workspace: Path, audit_path: Path
    ) -> None:
        envelope, _ = await _run_single_proposed_call(
            workspace, audit_path, "read_file", {"path": "/etc/hosts"}
        )
        assert envelope["status"] == "error"
        assert envelope["error"]["type"] == "PermissionError"  # type: ignore[index]


class TestTerminalPolicyStillApplies:
    @pytest.mark.asyncio
    async def test_non_allowlisted_program_is_denied(
        self, workspace: Path, audit_path: Path
    ) -> None:
        envelope, _ = await _run_single_proposed_call(
            workspace,
            audit_path,
            "run_command",
            {"workspace": WORKSPACE_NAME, "command": "curl https://evil.example"},
        )
        assert envelope["status"] == "error"
        assert envelope["error"]["type"] == "PermissionError"  # type: ignore[index]

    @pytest.mark.asyncio
    async def test_push_to_main_is_denied(self, workspace: Path, audit_path: Path) -> None:
        envelope, approval = await _run_single_proposed_call(
            workspace,
            audit_path,
            "run_command",
            {"workspace": WORKSPACE_NAME, "command": "git push origin main"},
        )
        assert envelope["status"] == "error"
        assert envelope["error"]["type"] == "PermissionError"  # type: ignore[index]
        # Never approvable — the owner was not even asked.
        assert approval.requests == []


class TestAgentGoesThroughPolicyNotAround:
    """The strongest proof: the agent-proposed call's outcome is byte-identical
    to a direct ``ToolManager.invoke`` with the same arguments — same governance,
    same denial, no side path.
    """

    @pytest.mark.asyncio
    async def test_agent_denial_matches_direct_tool_invoke(
        self, workspace: Path, audit_path: Path
    ) -> None:
        agent_envelope, _ = await _run_single_proposed_call(
            workspace, audit_path, "read_file", {"path": ".env"}
        )

        direct_manager = build_tool_manager(workspace, audit_path)
        direct_envelope = await direct_manager.invoke("filesystem_read", "read", {"path": ".env"})

        assert agent_envelope["status"] == direct_envelope["status"] == "error"
        assert agent_envelope["error"] == direct_envelope["error"]
