"""Shared harness for the Phase 2E Agent tests.

The whole point of these tests is that an agent-proposed tool call goes through
the SAME governance a human ``/tool`` uses — so this harness wires the REAL
Tool Manager over the REAL filesystem + terminal tools + REAL Policy Engine +
REAL blocklist, pointed at a temp workspace. Nothing about the decision path is
mocked; only the LLM (a scripted ``FakeProvider``) and the network are fake.

Excluded from mypy --strict like the rest of tests/fixtures.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.fake_provider import FakeProvider

from backend.agents.orchestrator import AgentOrchestrator
from backend.core.interfaces import (
    LLMFinishReason,
    LLMToolCall,
    LLMToolResponse,
    LLMUsage,
    ToolApprovalRequest,
)
from backend.managers.tool_manager import ToolManager
from backend.security.audit import AuditLog
from backend.security.blocklist import PathValidator
from backend.tools.filesystem import FilesystemReadTool, FilesystemWriteTool
from backend.tools.terminal import TerminalTool

# The single workspace name the harness's terminal tool is scoped to. Agent
# tool calls that touch the terminal must use this name.
WORKSPACE_NAME = "test"


def build_tool_manager(workspace: Path, audit_path: Path) -> ToolManager:
    """A real ToolManager governing a temp workspace: filesystem read/write
    (jailed to ``workspace`` via a PathValidator) and terminal (scoped to the
    same single workspace). The hard credential blocklist is NOT injectable and
    applies regardless — exactly as in production.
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
    return ToolManager(tools=tools, audit_log=AuditLog(audit_path))


def build_orchestrator(
    workspace: Path, audit_path: Path, *, max_iterations: int = 6
) -> AgentOrchestrator:
    return AgentOrchestrator(
        build_tool_manager(workspace, audit_path), max_iterations=max_iterations
    )


def tool_call_response(
    name: str,
    arguments: Mapping[str, object],
    *,
    call_id: str = "call_1",
    text: str = "",
) -> LLMToolResponse:
    """A scripted LLM response that proposes ONE tool call."""
    return LLMToolResponse(
        text=text,
        calls=(LLMToolCall(id=call_id, name=name, arguments=dict(arguments)),),
        usage=LLMUsage(input_tokens=1, output_tokens=1),
        finish_reason=LLMFinishReason.COMPLETE,
    )


def multi_tool_call_response(
    calls: list[tuple[str, Mapping[str, object]]], *, text: str = ""
) -> LLMToolResponse:
    """A scripted response proposing SEVERAL tool calls in one turn (parallel)."""
    return LLMToolResponse(
        text=text,
        calls=tuple(
            LLMToolCall(id=f"call_{i}", name=name, arguments=dict(args))
            for i, (name, args) in enumerate(calls)
        ),
        usage=LLMUsage(input_tokens=1, output_tokens=1),
        finish_reason=LLMFinishReason.COMPLETE,
    )


def final_text_response(text: str) -> LLMToolResponse:
    """A scripted response with a final answer and NO tool calls (ends the loop)."""
    return LLMToolResponse(
        text=text,
        calls=(),
        usage=LLMUsage(input_tokens=1, output_tokens=1),
        finish_reason=LLMFinishReason.COMPLETE,
    )


def scripted_provider(*responses: LLMToolResponse) -> FakeProvider:
    """A FakeProvider that returns the given tool responses in order, then falls
    back to a plain final answer once the script is exhausted.
    """
    return FakeProvider(tool_responses=list(responses))


class ApprovalRecorder:
    """An approval callback that records every request and returns a fixed
    answer — so a test can assert the owner WAS prompted and control the
    outcome. Proves the agent proposing an action does not pre-approve it.
    """

    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.requests: list[ToolApprovalRequest] = []

    async def __call__(self, request: ToolApprovalRequest) -> bool:
        self.requests.append(request)
        return self.answer


class ToolResultRecorder:
    """An ``on_tool_result`` callback that records each surfaced invocation."""

    def __init__(self) -> None:
        self.invocations: list[object] = []

    async def __call__(self, invocation: object) -> None:
        self.invocations.append(invocation)
