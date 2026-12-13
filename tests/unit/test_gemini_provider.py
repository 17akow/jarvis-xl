"""Unit tests for backend.providers.gemini's pure logic: error
normalization and message-shape conversion. No network calls — these
exercise ``_normalize_error``/``_split_messages`` directly with
constructed SDK exception/type instances, never a real ``GeminiProvider``
against the live API (see tests/integration/test_gemini_live.py for that,
skipped by default).
"""

from __future__ import annotations

import httpx
import pytest
from google.genai import errors, types

from backend.core.interfaces import LLMFinishReason, LLMMessage, LLMUsage
from backend.core.llm_exceptions import (
    LLMAuthenticationError,
    LLMInvalidRequestError,
    LLMNetworkError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from backend.providers.gemini import (
    _FINISH_REASON_MAP,
    _normalize_error,
    _split_messages,
    _usage_from,
)


def _api_error(code: int, message: str = "boom") -> errors.APIError:
    return errors.APIError(code=code, response_json={"error": {"message": message}})


class TestErrorNormalization:
    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            (401, LLMAuthenticationError),
            (403, LLMAuthenticationError),
            (429, LLMRateLimitError),
            (400, LLMInvalidRequestError),
            (404, LLMInvalidRequestError),
            (422, LLMInvalidRequestError),
            (500, LLMProviderUnavailableError),
            (503, LLMProviderUnavailableError),
        ],
    )
    def test_api_error_codes_map_to_documented_categories(self, code: int, expected: type) -> None:
        normalized = _normalize_error(_api_error(code))
        assert isinstance(normalized, expected)

    def test_asyncio_timeout_maps_to_timeout_error(self) -> None:
        normalized = _normalize_error(TimeoutError("deadline exceeded"))
        assert isinstance(normalized, LLMTimeoutError)

    def test_httpx_timeout_maps_to_timeout_error(self) -> None:
        normalized = _normalize_error(httpx.ConnectTimeout("timed out"))
        assert isinstance(normalized, LLMTimeoutError)

    def test_httpx_network_error_maps_to_network_error(self) -> None:
        normalized = _normalize_error(httpx.ConnectError("connection refused"))
        assert isinstance(normalized, LLMNetworkError)

    def test_unknown_exception_maps_to_provider_unavailable(self) -> None:
        normalized = _normalize_error(RuntimeError("something unexpected"))
        assert isinstance(normalized, LLMProviderUnavailableError)

    def test_normalized_error_message_never_exposes_raw_exception_type_name(self) -> None:
        """Callers must never see a raw SDK exception — the normalized
        error's message should be human-readable text, not a repr
        leaking the original exception's class.
        """
        normalized = _normalize_error(_api_error(429, message="Resource exhausted"))
        assert "Resource exhausted" in str(normalized)
        assert "APIError" not in str(normalized)


class TestMessageSplitting:
    def test_user_and_assistant_map_to_user_and_model_roles(self) -> None:
        contents, system = _split_messages(
            [
                LLMMessage(role="user", content="hi"),
                LLMMessage(role="assistant", content="hello"),
            ]
        )

        assert [c.role for c in contents] == ["user", "model"]
        assert system is None

    def test_system_messages_are_extracted_not_included_in_contents(self) -> None:
        """Gemini has no "system" role in `contents` — system instructions
        go through a separate config field.
        """
        contents, system = _split_messages(
            [
                LLMMessage(role="system", content="Be concise."),
                LLMMessage(role="user", content="hi"),
            ]
        )

        assert len(contents) == 1
        assert contents[0].role == "user"
        assert system == "Be concise."

    def test_multiple_system_messages_are_joined(self) -> None:
        _, system = _split_messages(
            [
                LLMMessage(role="system", content="First."),
                LLMMessage(role="system", content="Second."),
            ]
        )
        assert system == "First.\nSecond."

    def test_content_text_is_preserved(self) -> None:
        contents, _ = _split_messages([LLMMessage(role="user", content="salom")])
        assert contents[0].parts is not None
        assert contents[0].parts[0].text == "salom"


def test_finish_reason_map_covers_stop_and_max_tokens() -> None:
    assert _FINISH_REASON_MAP[types.FinishReason.STOP] is LLMFinishReason.COMPLETE
    assert _FINISH_REASON_MAP[types.FinishReason.MAX_TOKENS] is LLMFinishReason.MAX_TOKENS


class TestUsageNormalization:
    def test_output_tokens_includes_thinking_tokens(self) -> None:
        """Real bug found live: thinking-enabled Gemini models bill
        reasoning as output tokens via a separate `thoughts_token_count`
        field. Counting only `candidates_token_count` silently
        undercounts real spend (observed: 1 visible token, 72 thinking
        tokens, for one short reply) -- the exact "discovered on a
        bill" failure Task 3 exists to prevent.
        """
        usage_metadata = types.GenerateContentResponseUsageMetadata(
            prompt_token_count=8,
            candidates_token_count=1,
            thoughts_token_count=72,
        )

        usage = _usage_from(usage_metadata)

        assert usage.input_tokens == 8
        assert usage.output_tokens == 73  # 1 visible + 72 thinking

    def test_missing_thoughts_token_count_defaults_to_zero(self) -> None:
        """Non-thinking models (or responses without any reasoning)
        simply omit the field -- must not crash or be treated as an error.
        """
        usage_metadata = types.GenerateContentResponseUsageMetadata(
            prompt_token_count=8,
            candidates_token_count=5,
            thoughts_token_count=None,
        )

        usage = _usage_from(usage_metadata)

        assert usage.output_tokens == 5

    def test_none_usage_metadata_returns_zero_usage(self) -> None:
        assert _usage_from(None) == LLMUsage(input_tokens=0, output_tokens=0)
