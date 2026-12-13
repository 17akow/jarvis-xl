"""ONE integration test against the REAL Gemini API — real network, real
tokens spent, real money (see backend/services/budget.py's docstring).
Everything else in this test suite runs against ``FakeProvider``; this
is the one exception, and it stays exactly one test on purpose.

Skipped automatically when no API key is stored in the OS keychain —
the default state in CI and on a fresh checkout — rather than relying
on the ``integration`` marker alone (a marker doesn't skip anything by
itself without extra pytest-cli plumbing this project doesn't otherwise
need).

To run it for real: store a key first (see
``scripts/setup/store_api_key.py``), then:
    pytest tests/integration/test_gemini_live.py -m integration -v
"""

from __future__ import annotations

import pytest

from backend.core.interfaces import LLMMessage, LLMToolSpec
from backend.providers.gemini import GeminiProvider
from backend.security.secrets import MissingAPIKeyError, get_api_key

pytestmark = pytest.mark.integration


def _has_gemini_key() -> bool:
    try:
        get_api_key("gemini")
    except MissingAPIKeyError:
        return False
    return True


@pytest.mark.skipif(not _has_gemini_key(), reason="No Gemini API key stored in the OS keychain.")
@pytest.mark.asyncio
async def test_generate_returns_a_real_response() -> None:
    provider = GeminiProvider()
    await provider.initialize()

    response = await provider.generate(
        [LLMMessage(role="user", content="Reply with exactly the word: pong")]
    )

    assert response.text.strip() != ""
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0


@pytest.mark.skipif(not _has_gemini_key(), reason="No Gemini API key stored in the OS keychain.")
@pytest.mark.asyncio
async def test_generate_with_tools_proposes_a_real_function_call() -> None:
    """Phase 2E: the REAL Gemini function-calling round trip (the rest of the
    tool-calling suite runs against FakeProvider). Given a clear instruction and
    one tool, the model should propose a call to it, returned as a normalized
    ``LLMToolCall`` — no google.genai type leaking out.
    """
    provider = GeminiProvider()
    await provider.initialize()

    weather = LLMToolSpec(
        name="get_weather",
        description="Get the current weather for a city.",
        parameters={
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    )
    response = await provider.generate_with_tools(
        [LLMMessage(role="user", content="Use the get_weather tool for Paris.")],
        [weather],
    )

    assert response.usage.input_tokens > 0
    assert response.calls, "the model should have proposed a tool call"
    call = response.calls[0]
    assert call.name == "get_weather"
    assert call.arguments.get("city", "").lower().startswith("paris")
