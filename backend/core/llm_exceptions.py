"""Normalized LLM provider errors.

Every provider adapter (currently just ``backend/providers/gemini.py``)
translates its SDK's own exception types into exactly one of these
before letting an error cross the provider boundary. Callers —
``backend/api/chat_service.py``, routes, tests — must never see a raw
provider SDK exception (MODEL_PROVIDER.md §13: "Errors are normalized
before returning to callers"; §19 "Provider changes must not affect
agents"). The six categories below are copied verbatim from §13.

Kept separate from ``backend/core/exceptions.py`` (Service Registry /
DI container errors — an unrelated concern with its own docstring
scope) rather than mixed into it.
"""

from __future__ import annotations


class LLMProviderError(Exception):
    """Base class for all normalized LLM provider errors."""


class LLMAuthenticationError(LLMProviderError):
    """The provider rejected our credentials (invalid/expired/revoked API key)."""


class LLMTimeoutError(LLMProviderError):
    """The provider did not respond within the call's timeout."""


class LLMRateLimitError(LLMProviderError):
    """The provider is throttling us (its own rate limit, not our budget breaker).

    ``retry_after`` is how long the provider asked us to wait, in seconds,
    when it said — parsed from its message by the adapter, since none of
    these SDKs surface it as a field we can reach. ``None`` means it did
    not say, which is different from "wait zero": see
    ``backend/core/llm_retry.py``, which refuses to guess one.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMNetworkError(LLMProviderError):
    """A network-level failure occurred reaching the provider (DNS, connection reset, etc.)."""


class LLMInvalidRequestError(LLMProviderError):
    """The request itself was rejected as malformed (bad params, unsupported model, etc.)."""


class LLMProviderUnavailableError(LLMProviderError):
    """The provider is up but reports itself unable to serve the request (e.g. 5xx)."""
