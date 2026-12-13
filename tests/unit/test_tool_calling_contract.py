"""Phase 2E — the provider tool-calling contract (Task 4).

``generate_with_tools`` is provider-agnostic: the Agent drives it through
normalized types only (LLMToolSpec / LLMToolCall / ToolResult / LLMToolResponse)
and never sees a provider-native tool shape. These tests pin that contract
against ``FakeProvider`` (no network) and confirm both real adapters implement
it; the REAL round trip against Gemini lives behind the integration marker in
``tests/integration/test_gemini_live.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.agent_harness import (
    build_orchestrator,
    final_text_response,
    scripted_provider,
    tool_call_response,
)
from tests.fixtures.fake_provider import FakeProvider

from backend.agents import catalog
from backend.agents.base import AgentOutcomeKind
from backend.core.interfaces import (
    AssistantToolCall,
    ILLMProvider,
    LLMToolResponse,
    ToolResult,
)
from backend.providers.anthropic import AnthropicProvider
from backend.providers.gemini import GeminiProvider
from backend.services.budget import BudgetGuard


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "readme.md").write_text("hello", encoding="utf-8")
    return tmp_path


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-audit.log"


class TestFakeProviderHonorsTheContract:
    @pytest.mark.asyncio
    async def test_returns_scripted_responses_in_order_then_falls_back(self) -> None:
        provider = FakeProvider(
            tool_responses=[
                tool_call_response("read_file", {"path": "x"}),
                final_text_response("final"),
            ]
        )

        first = await provider.generate_with_tools([], catalog.specs())
        second = await provider.generate_with_tools([], catalog.specs())
        third = await provider.generate_with_tools([], catalog.specs())

        assert isinstance(first, LLMToolResponse)
        assert first.calls and first.calls[0].name == "read_file"
        assert second.calls == () and second.text == "final"
        # Script exhausted -> a plain final answer, no calls.
        assert third.calls == ()

    @pytest.mark.asyncio
    async def test_the_agent_hands_the_provider_normalized_specs(
        self, workspace: Path, audit_path: Path
    ) -> None:
        provider = scripted_provider(final_text_response("hi"))
        orchestrator = build_orchestrator(workspace, audit_path)

        await orchestrator.run_turn(
            user_message="hello",
            history=[],
            provider=provider,
            budget=BudgetGuard("gemini"),
            approval_callback=_approve,
            on_tool_result=None,
        )

        # The provider received the catalog's provider-neutral specs (JSON
        # Schema), not any provider-native tool object.
        specs = provider.received_tool_specs[0]
        names = {s.name for s in specs}
        assert "read_file" in names and "run_claude_code" in names
        assert all(s.parameters["type"] == "object" for s in specs)


class TestProviderAgnosticLoop:
    @pytest.mark.asyncio
    async def test_same_script_same_outcome_regardless_of_provider_instance(
        self, workspace: Path, audit_path: Path
    ) -> None:
        # Two independent fake providers, identically scripted, stand in for
        # "two different providers": the Agent's behavior depends only on the
        # ILLMProvider contract, not the instance.
        def script() -> FakeProvider:
            return scripted_provider(
                tool_call_response("read_file", {"path": "readme.md"}),
                final_text_response("the file says hello"),
            )

        results = []
        for _ in range(2):
            orchestrator = build_orchestrator(workspace, audit_path)
            outcome = await orchestrator.run_turn(
                user_message="read readme.md",
                history=[],
                provider=script(),
                budget=BudgetGuard("gemini"),
                approval_callback=_approve,
                on_tool_result=None,
            )
            results.append((outcome.kind, outcome.text, len(outcome.invocations)))

        assert results[0] == results[1]
        assert results[0][0] is AgentOutcomeKind.ACTED


class TestNormalizedConversationRoundTrips:
    @pytest.mark.asyncio
    async def test_second_call_replays_assistant_tool_call_and_result(
        self, workspace: Path, audit_path: Path
    ) -> None:
        provider = scripted_provider(
            tool_call_response("read_file", {"path": "readme.md"}, call_id="c1"),
            final_text_response("done"),
        )
        orchestrator = build_orchestrator(workspace, audit_path)

        await orchestrator.run_turn(
            user_message="read it",
            history=[],
            provider=provider,
            budget=BudgetGuard("gemini"),
            approval_callback=_approve,
            on_tool_result=None,
        )

        # The conversation the model saw on its 2nd call carries its own request
        # (AssistantToolCall) followed by the result (ToolResult) — the
        # normalized round trip, no provider-native shapes.
        second = provider.received_tool_conversations[1]
        assert any(isinstance(item, AssistantToolCall) for item in second)
        results = [item for item in second if isinstance(item, ToolResult)]
        assert results and results[0].call_id == "c1"


class TestBothRealProvidersImplementToolCalling:
    """ABC construction already guarantees the method exists (Python refuses to
    instantiate a class with an unimplemented abstract method); this makes the
    guarantee explicit and grep-able.
    """

    def test_gemini_and_anthropic_expose_generate_with_tools(self) -> None:
        for provider in (GeminiProvider(), AnthropicProvider()):
            assert isinstance(provider, ILLMProvider)
            assert callable(provider.generate_with_tools)


async def _approve(_req: object) -> bool:
    return True
