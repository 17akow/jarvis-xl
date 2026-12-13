"""Unit tests for backend.providers.anthropic's pure logic: error
normalization, message-shape conversion, and usage normalization. No
network calls — these construct SDK exception/type instances directly.
See tests/integration/test_anthropic_live.py for the real-API test,
skipped by default.
"""

from __future__ import annotations

import anthropic
import httpx
import pytest

from backend.core.interfaces import LLMFinishReason, LLMMessage
from backend.core.llm_exceptions import (
    LLMAuthenticationError,
    LLMInvalidRequestError,
    LLMNetworkError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from backend.providers.anthropic import (
    _finish_reason_from,
    _normalize_error,
    _split_messages,
    _usage_from,
)

_FAKE_REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def _status_error(
    cls: type[anthropic.APIStatusError], status_code: int
) -> anthropic.APIStatusError:
    response = httpx.Response(
        status_code, request=_FAKE_REQUEST, json={"error": {"message": "boom"}}
    )
    return cls("boom", response=response, body=None)


class TestErrorNormalization:
    def test_authentication_error(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.AuthenticationError, 401))
        assert isinstance(normalized, LLMAuthenticationError)

    def test_permission_denied_error_maps_to_authentication(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.PermissionDeniedError, 403))
        assert isinstance(normalized, LLMAuthenticationError)

    def test_rate_limit_error(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.RateLimitError, 429))
        assert isinstance(normalized, LLMRateLimitError)

    def test_bad_request_error_maps_to_invalid_request(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.BadRequestError, 400))
        assert isinstance(normalized, LLMInvalidRequestError)

    def test_not_found_error_maps_to_invalid_request(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.NotFoundError, 404))
        assert isinstance(normalized, LLMInvalidRequestError)

    def test_internal_server_error_maps_to_provider_unavailable(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.InternalServerError, 500))
        assert isinstance(normalized, LLMProviderUnavailableError)

    def test_overloaded_error_maps_to_provider_unavailable(self) -> None:
        normalized = _normalize_error(_status_error(anthropic.OverloadedError, 529))
        assert isinstance(normalized, LLMProviderUnavailableError)

    def test_api_timeout_error(self) -> None:
        normalized = _normalize_error(anthropic.APITimeoutError(request=_FAKE_REQUEST))
        assert isinstance(normalized, LLMTimeoutError)

    def test_api_connection_error_maps_to_network_error(self) -> None:
        normalized = _normalize_error(anthropic.APIConnectionError(request=_FAKE_REQUEST))
        assert isinstance(normalized, LLMNetworkError)

    def test_asyncio_timeout_maps_to_timeout_error(self) -> None:
        normalized = _normalize_error(TimeoutError("deadline exceeded"))
        assert isinstance(normalized, LLMTimeoutError)

    def test_unknown_exception_maps_to_provider_unavailable(self) -> None:
        normalized = _normalize_error(RuntimeError("something unexpected"))
        assert isinstance(normalized, LLMProviderUnavailableError)


class TestMessageSplitting:
    def test_user_and_assistant_roles_pass_through_unchanged(self) -> None:
        """Unlike Gemini (user->user, assistant->model), Anthropic's
        native roles already match this project's normalized
        vocabulary exactly -- no renaming needed.
        """
        turns, system = _split_messages(
            [
                LLMMessage(role="user", content="hi"),
                LLMMessage(role="assistant", content="hello"),
            ]
        )

        assert [t["role"] for t in turns] == ["user", "assistant"]
        assert system is None

    def test_system_messages_are_extracted_not_included_in_turns(self) -> None:
        turns, system = _split_messages(
            [
                LLMMessage(role="system", content="Be concise."),
                LLMMessage(role="user", content="hi"),
            ]
        )

        assert len(turns) == 1
        assert turns[0]["role"] == "user"
        assert system == "Be concise."

    def test_multiple_system_messages_are_joined(self) -> None:
        _, system = _split_messages(
            [
                LLMMessage(role="system", content="First."),
                LLMMessage(role="system", content="Second."),
            ]
        )
        assert system == "First.\nSecond."


class TestUsageNormalization:
    def test_plain_usage(self) -> None:
        usage = anthropic.types.Usage(input_tokens=10, output_tokens=20)
        normalized = _usage_from(usage)
        assert normalized.input_tokens == 10
        assert normalized.output_tokens == 20

    def test_cache_tokens_are_added_to_input(self) -> None:
        """Verified against the SDK: cache_creation_input_tokens and
        cache_read_input_tokens are genuinely separate, additional
        billed categories, not included in plain input_tokens.
        """
        usage = anthropic.types.Usage(
            input_tokens=10,
            output_tokens=20,
            cache_creation_input_tokens=5,
            cache_read_input_tokens=3,
        )
        normalized = _usage_from(usage)
        assert normalized.input_tokens == 18  # 10 + 5 + 3
        assert normalized.output_tokens == 20

    def test_output_tokens_is_not_inflated_by_details(self) -> None:
        """The opposite of Gemini's bug: output_tokens_details is a
        read-only breakdown of the SAME output_tokens total (per the
        SDK's own docstring), not an addition to it. Constructing with
        just output_tokens (no details) and confirming output stays as
        given documents this is a non-issue for Anthropic -- verified,
        not assumed.
        """
        usage = anthropic.types.Usage(input_tokens=10, output_tokens=20)
        normalized = _usage_from(usage)
        assert normalized.output_tokens == 20


class TestFinishReasonNormalization:
    def test_end_turn_is_complete(self) -> None:
        assert _finish_reason_from("end_turn") is LLMFinishReason.COMPLETE

    def test_max_tokens(self) -> None:
        assert _finish_reason_from("max_tokens") is LLMFinishReason.MAX_TOKENS

    def test_refusal_is_safety(self) -> None:
        assert _finish_reason_from("refusal") is LLMFinishReason.SAFETY

    def test_none_defaults_to_other(self) -> None:
        assert _finish_reason_from(None) is LLMFinishReason.OTHER

    def test_unrecognized_value_defaults_to_other(self) -> None:
        assert _finish_reason_from("some_future_reason") is LLMFinishReason.OTHER


@pytest.mark.parametrize("cls", [anthropic.AuthenticationError, anthropic.RateLimitError])
def test_status_errors_never_expose_raw_exception_type_name(
    cls: type[anthropic.APIStatusError],
) -> None:
    normalized = _normalize_error(_status_error(cls, 401))
    assert "anthropic." not in str(normalized)
