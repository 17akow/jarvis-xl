"""ILLMProvider contract tests, run against FakeProvider only — no
network, ever. These pin down the *shape* every provider must honor
(generate() returns one LLMResponse; stream() yields chunks then a
final done=True chunk carrying usage).

Phase 2A2's second, genuinely different provider (Anthropic Claude)
is checked against this same shape too — see
``TestBothConcreteProvidersSatisfyTheContract`` below for the
structural check, and ``tests/integration/test_gemini_live.py`` /
``test_anthropic_live.py`` for both actually exercising it against
their real APIs (skipped without a key).
"""

from __future__ import annotations

import pytest
from tests.fixtures.fake_provider import FakeProvider

from backend.core.interfaces import ILLMProvider, LLMFinishReason, LLMMessage
from backend.providers.anthropic import AnthropicProvider
from backend.providers.gemini import GeminiProvider


class TestGenerateContract:
    @pytest.mark.asyncio
    async def test_returns_complete_response(self) -> None:
        provider = FakeProvider(response_text="hello there", input_tokens=3, output_tokens=4)

        response = await provider.generate([LLMMessage(role="user", content="hi")])

        assert response.text == "hello there"
        assert response.usage.input_tokens == 3
        assert response.usage.output_tokens == 4
        assert response.finish_reason == LLMFinishReason.COMPLETE

    @pytest.mark.asyncio
    async def test_receives_the_messages_passed_in(self) -> None:
        provider = FakeProvider()
        messages = [LLMMessage(role="user", content="salom")]

        await provider.generate(messages)

        assert provider.received_messages == [messages]


class TestStreamContract:
    @pytest.mark.asyncio
    async def test_yields_incremental_chunks_then_a_final_done_chunk(self) -> None:
        provider = FakeProvider(chunks=["Sal", "om", "!"], input_tokens=2, output_tokens=3)

        chunks = [chunk async for chunk in provider.stream([LLMMessage(role="user", content="hi")])]

        assert [c.text for c in chunks[:-1]] == ["Sal", "om", "!"]
        assert all(not c.done for c in chunks[:-1])
        assert chunks[-1].done is True
        assert chunks[-1].usage is not None
        assert chunks[-1].usage.input_tokens == 2
        assert chunks[-1].usage.output_tokens == 3
        assert chunks[-1].finish_reason == LLMFinishReason.COMPLETE

    @pytest.mark.asyncio
    async def test_concatenated_chunk_text_matches_full_response(self) -> None:
        provider = FakeProvider(chunks=["The ", "quick ", "fox"])

        chunks = [chunk async for chunk in provider.stream([LLMMessage(role="user", content="hi")])]

        assert "".join(c.text for c in chunks) == "The quick fox"

    @pytest.mark.asyncio
    async def test_early_abandonment_closes_the_generator(self) -> None:
        """Simulates a consumer stopping early (e.g. a WS client
        disconnecting mid-stream) — the generator's cleanup (`finally`)
        must still run so no in-flight call is leaked.
        """
        provider = FakeProvider(chunks=["a", "b", "c", "d"])

        agen = provider.stream([LLMMessage(role="user", content="hi")])
        await anext(agen)
        await agen.aclose()

        assert provider.stream_closed is True


class TestHealthCheckContract:
    @pytest.mark.asyncio
    async def test_returns_a_status_field(self) -> None:
        provider = FakeProvider()
        await provider.initialize()

        result = await provider.health_check()

        assert result["status"] == "healthy"

    async def test_reports_unhealthy_before_initialize_is_called(self) -> None:
        """Matches the real providers' contract (see gemini.py/anthropic.py's
        _require_client()): a provider that was never initialized — or
        whose initialize() failed — must report unhealthy, not crash and
        not silently claim to be healthy. Found live in the Phase 2A2
        acceptance gate: running the real app with only a Gemini key
        configured correctly reported Claude as unhealthy this same way.
        """
        provider = FakeProvider()

        result = await provider.health_check()

        assert result["status"] == "unhealthy"


class TestBothConcreteProvidersSatisfyTheContract:
    """Structural, no-network check: both real adapters are genuine
    ``ILLMProvider`` subclasses implementing every abstract method —
    Python's ABC machinery already refuses to construct a class with
    any abstract method left unimplemented, so successfully
    constructing each one here *is* the proof, not just a formality.
    Behavioral proof against the real APIs lives in the live
    integration tests, not here.
    """

    def test_gemini_provider_is_a_valid_illmprovider(self) -> None:
        assert isinstance(GeminiProvider(), ILLMProvider)

    def test_anthropic_provider_is_a_valid_illmprovider(self) -> None:
        assert isinstance(AnthropicProvider(), ILLMProvider)
