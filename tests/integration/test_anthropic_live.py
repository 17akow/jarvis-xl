"""ONE integration test against the REAL Anthropic API — real network,
real tokens spent, real money, and significantly more expensive per
token than Gemini (see backend/services/budget.py's PROVIDER_LIMITS).
Everything else in this test suite runs against ``FakeProvider``; this
is the one exception, and it stays exactly one test on purpose.

Skipped automatically when no API key is stored in the OS keychain —
same pattern as tests/integration/test_gemini_live.py.

To run it for real: store a key first (see
``scripts/setup/store_api_key.py`` — provider name ``claude``), then:
    pytest tests/integration/test_anthropic_live.py -m integration -v
"""

from __future__ import annotations

import pytest

from backend.core.interfaces import LLMMessage
from backend.providers.anthropic import AnthropicProvider, _usage_from
from backend.security.secrets import MissingAPIKeyError, get_api_key

pytestmark = pytest.mark.integration


def _has_claude_key() -> bool:
    try:
        get_api_key("claude")
    except MissingAPIKeyError:
        return False
    return True


@pytest.mark.skipif(not _has_claude_key(), reason="No Claude API key stored in the OS keychain.")
@pytest.mark.asyncio
async def test_generate_returns_a_real_response_and_usage_reconciles() -> None:
    provider = AnthropicProvider()
    await provider.initialize()
    client = provider._client  # noqa: SLF001 - reaching in deliberately, see below
    assert client is not None

    raw_message = await client.messages.create(
        model="claude-sonnet-5",
        max_tokens=32,
        messages=[{"role": "user", "content": "Reply with exactly the word: pong"}],
    )

    # Cross-check the normalization against the SDK's own raw response,
    # not just against our own code's belief about what it did — this
    # is exactly the check that would have caught 2A's thinking-token
    # undercount if applied to Gemini at the time.
    normalized = _usage_from(raw_message.usage)
    assert normalized.input_tokens == raw_message.usage.input_tokens + (
        raw_message.usage.cache_creation_input_tokens or 0
    ) + (raw_message.usage.cache_read_input_tokens or 0)
    assert normalized.output_tokens == raw_message.usage.output_tokens

    # For an ordinary, non-cached short request, cache fields should be
    # empty -- confirms the assumption empirically rather than only in
    # a docstring.
    assert not raw_message.usage.cache_creation_input_tokens
    assert not raw_message.usage.cache_read_input_tokens

    response = await provider.generate(
        [LLMMessage(role="user", content="Reply with exactly the word: pong")]
    )

    assert response.text.strip() != ""
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0
