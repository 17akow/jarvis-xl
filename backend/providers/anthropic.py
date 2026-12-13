"""Anthropic Claude provider adapter.

The **only** file in this codebase allowed to import ``anthropic``
(enforced by ``tests/unit/test_provider_boundary.py``, extended this
phase to cover both provider SDKs). Every public method takes and
returns only the normalized types from ``backend.core.interfaces`` and
raises only ``backend.core.llm_exceptions`` types — same contract as
``backend/providers/gemini.py``, no exceptions.

Anthropic is docs/MODEL_PROVIDER.md §8's provider recommended for "Long
reasoning, Large software projects, Documentation, Architecture" — this
phase routes coding-flavored requests to it (backend/services/router.py),
subject to per-request user approval (backend/api/routes.py), since it
is significantly more expensive per token than Gemini
(backend/services/budget.py's PROVIDER_LIMITS reflects that).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping
from typing import Any, cast

import anthropic
import httpx

from backend.core.interfaces import (
    AgentTurn,
    AssistantToolCall,
    ILLMProvider,
    LLMChunk,
    LLMFinishReason,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMToolResponse,
    LLMToolSpec,
    LLMUsage,
    ToolResult,
)
from backend.core.llm_exceptions import (
    LLMAuthenticationError,
    LLMInvalidRequestError,
    LLMNetworkError,
    LLMProviderError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from backend.security.secrets import get_api_key
from backend.services.budget import PROVIDER_LIMITS

# See gemini.py's PROVIDER_NAME for what this key is used for.
PROVIDER_NAME = "claude"

_DEFAULT_MODEL = "claude-sonnet-5"
_REQUEST_TIMEOUT_SECONDS = 30.0
_CHUNK_TIMEOUT_SECONDS = 15.0

_STOP_REASON_MAP: dict[str, LLMFinishReason] = {
    "end_turn": LLMFinishReason.COMPLETE,
    "stop_sequence": LLMFinishReason.COMPLETE,
    "max_tokens": LLMFinishReason.MAX_TOKENS,
    "refusal": LLMFinishReason.SAFETY,
}


class AnthropicProvider(ILLMProvider):
    """``ILLMProvider`` implementation backed by the ``anthropic`` SDK."""

    def __init__(self) -> None:
        self._client: anthropic.AsyncAnthropic | None = None

    async def initialize(self) -> None:
        """Build the SDK client using the key from the OS keychain.

        Raises ``backend.security.secrets.MissingAPIKeyError`` (not
        caught/normalized here — this is a startup-time configuration
        failure, not a per-request provider error) if no key is stored.
        Stored under the same ``PROVIDER_NAME`` key via the same
        ``scripts/setup/store_api_key.py`` script used for Gemini — no
        second storage mechanism.
        """
        api_key = get_api_key(PROVIDER_NAME)
        self._client = anthropic.AsyncAnthropic(api_key=api_key)

    async def generate(self, messages: list[LLMMessage]) -> LLMResponse:
        client = self._require_client()
        turns, system = _split_messages(messages)
        try:
            response = await asyncio.wait_for(
                client.messages.create(
                    model=_DEFAULT_MODEL,
                    max_tokens=_max_output_tokens(),
                    messages=turns,
                    system=system if system is not None else anthropic.omit,
                ),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            raise _normalize_error(exc) from exc

        text = "".join(block.text for block in response.content if block.type == "text")
        usage = _usage_from(response.usage)
        finish_reason = _finish_reason_from(response.stop_reason)
        return LLMResponse(
            text=text,
            usage=usage,
            finish_reason=finish_reason,
            model=_DEFAULT_MODEL,
            provider="anthropic",
        )

    async def stream(self, messages: list[LLMMessage]) -> AsyncGenerator[LLMChunk, None]:
        client = self._require_client()
        turns, system = _split_messages(messages)
        stream_manager = client.messages.stream(
            model=_DEFAULT_MODEL,
            max_tokens=_max_output_tokens(),
            messages=turns,
            system=system if system is not None else anthropic.omit,
        )

        # Timeout structure deliberately mirrors gemini.py's, not a
        # single blanket deadline over the whole stream: __aenter__ (the
        # actual network request — see AsyncMessageStreamManager's
        # source, the request isn't sent until entered) gets
        # _REQUEST_TIMEOUT_SECONDS, and each subsequent chunk gets its
        # own _CHUNK_TIMEOUT_SECONDS gap. A single total-duration
        # timeout around the whole stream would incorrectly kill a
        # legitimately long response after N seconds even if every
        # individual chunk arrived promptly — total duration scales
        # with response length, the gap between chunks does not.
        try:
            stream = await asyncio.wait_for(
                stream_manager.__aenter__(), timeout=_REQUEST_TIMEOUT_SECONDS
            )
        except Exception as exc:
            raise _normalize_error(exc) from exc

        try:
            text_iter = stream.text_stream.__aiter__()
            while True:
                try:
                    text = await asyncio.wait_for(
                        text_iter.__anext__(), timeout=_CHUNK_TIMEOUT_SECONDS
                    )
                except StopAsyncIteration:
                    break
                if text:
                    yield LLMChunk(text=text)

            final_message = await stream.get_final_message()
        except LLMProviderError:
            raise
        except Exception as exc:
            raise _normalize_error(exc) from exc
        finally:
            # Guaranteed even if this generator is itself closed early
            # (aclosing() in chat_service.py, on a client disconnect) —
            # GeneratorExit propagates through this finally same as any
            # other exception, releasing the underlying HTTP connection.
            await stream_manager.__aexit__(None, None, None)

        yield LLMChunk(
            text="",
            done=True,
            usage=_usage_from(final_message.usage),
            finish_reason=_finish_reason_from(final_message.stop_reason),
        )

    async def generate_with_tools(
        self, conversation: list[AgentTurn], tools: list[LLMToolSpec]
    ) -> LLMToolResponse:
        """One non-streaming generation with tools, via Anthropic tool use.

        Implemented for real (the interface stays provider-agnostic — the
        2A2 lesson), but Claude's API key is deferred, so this path is
        contract-tested against the fake provider and cannot be live-run
        until a key is stored; every acceptance-gate run uses Gemini. If
        called without a key, ``_require_client`` raises
        ``LLMProviderUnavailableError`` the same as ``generate()`` does.
        """
        client = self._require_client()
        messages, system = _split_agent_turns(conversation)
        tool_params: list[anthropic.types.ToolParam] = [
            cast(
                "anthropic.types.ToolParam",
                {
                    "name": spec.name,
                    "description": spec.description,
                    "input_schema": dict(spec.parameters),
                },
            )
            for spec in tools
        ]
        try:
            response = await asyncio.wait_for(
                client.messages.create(
                    model=_DEFAULT_MODEL,
                    max_tokens=_max_output_tokens(),
                    messages=messages,
                    system=system if system is not None else anthropic.omit,
                    tools=tool_params,
                ),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            raise _normalize_error(exc) from exc

        text_parts: list[str] = []
        calls: list[LLMToolCall] = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                calls.append(
                    LLMToolCall(
                        id=block.id,
                        name=block.name,
                        arguments=cast("Mapping[str, Any]", block.input),
                    )
                )
        return LLMToolResponse(
            text="".join(text_parts),
            calls=tuple(calls),
            usage=_usage_from(response.usage),
            finish_reason=_finish_reason_from(response.stop_reason),
        )

    async def health_check(self) -> dict[str, Any]:
        try:
            client = self._require_client()
            await asyncio.wait_for(
                client.models.list(limit=1),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - health check reports, never raises
            return {
                "status": "unhealthy",
                "provider": PROVIDER_NAME,
                "error": str(_normalize_error(exc)),
            }
        return {"status": "healthy", "provider": PROVIDER_NAME}

    def _require_client(self) -> anthropic.AsyncAnthropic:
        """Raises ``LLMProviderUnavailableError`` (not a bare
        ``RuntimeError``) if ``initialize()`` was never called or
        failed — see ``backend/providers/gemini.py``'s identical method
        for why the normalized exception type matters here.
        """
        if self._client is None:
            raise LLMProviderUnavailableError(
                "AnthropicProvider.initialize() was never called or failed; no API key configured?"
            )
        return self._client


def _max_output_tokens() -> int:
    return PROVIDER_LIMITS[PROVIDER_NAME].max_output_tokens_per_request


def _split_messages(
    messages: list[LLMMessage],
) -> tuple[list[anthropic.types.MessageParam], str | None]:
    """Split normalized messages into Anthropic's shape.

    Unlike Gemini (whose native roles are "user"/"model", requiring a
    translation for "assistant"), Anthropic's native roles are exactly
    "user"/"assistant" — this project's normalized ``LLMMessage.role``
    vocabulary already matches the SDK's own, so no role renaming is
    needed here. System instructions still go through a separate
    top-level parameter, same as Gemini, not as a message role.
    """
    turns: list[anthropic.types.MessageParam] = []
    system_parts: list[str] = []
    for message in messages:
        if message.role == "system":
            system_parts.append(message.content)
            continue
        turns.append({"role": message.role, "content": message.content})
    system = "\n".join(system_parts) if system_parts else None
    return turns, system


def _split_agent_turns(
    conversation: list[AgentTurn],
) -> tuple[list[anthropic.types.MessageParam], str | None]:
    """Translate the normalized tool-loop conversation into Anthropic's
    message list. Assistant tool-call turns become ``tool_use`` content
    blocks on an assistant message; tool results become ``tool_result``
    blocks on a user message.

    Consecutive ``ToolResult`` turns are MERGED into a single user message:
    Anthropic requires every ``tool_use`` from one assistant turn to be
    answered by ``tool_result`` blocks in the immediately following user
    message, so parallel calls answered as separate user messages would be
    rejected. Gemini has no such rule (each response rides its own turn),
    which is why this merging lives in the adapter, not the Agent.
    """
    turns: list[anthropic.types.MessageParam] = []
    system_parts: list[str] = []
    index = 0
    count = len(conversation)
    while index < count:
        item = conversation[index]
        if isinstance(item, LLMMessage):
            if item.role == "system":
                system_parts.append(item.content)
            else:
                turns.append({"role": item.role, "content": item.content})
            index += 1
        elif isinstance(item, AssistantToolCall):
            blocks: list[anthropic.types.ContentBlockParam] = []
            if item.text:
                blocks.append({"type": "text", "text": item.text})
            for call in item.calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": dict(call.arguments),
                    }
                )
            turns.append({"role": "assistant", "content": blocks})
            index += 1
        else:  # ToolResult — merge the whole consecutive run into one user turn
            result_blocks: list[anthropic.types.ContentBlockParam] = []
            while index < count and isinstance(conversation[index], ToolResult):
                result = cast(ToolResult, conversation[index])
                result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": result.call_id,
                        "content": result.content,
                        "is_error": result.is_error,
                    }
                )
                index += 1
            turns.append({"role": "user", "content": result_blocks})
    system = "\n".join(system_parts) if system_parts else None
    return turns, system


def _usage_from(usage: anthropic.types.Usage) -> LLMUsage:
    """Normalize Anthropic's usage into input/output token counts.

    Verified against the SDK's own source (``anthropic/types/usage.py``):
    ``output_tokens`` is documented as "the inclusive, authoritative
    total used for billing" — any reasoning/thinking breakdown in
    ``output_tokens_details`` is a read-only decomposition of that same
    total, not an addition to it (the opposite of Gemini's
    ``thoughts_token_count``, which Gemini reports *separately* from
    the billed-but-visible ``candidates_token_count`` — see
    ``backend/providers/gemini.py``'s ``_usage_from`` for that bug and
    fix). Input tokens *do* have genuinely separate, additional
    categories — cache writes/reads are billed at different rates and
    are not included in plain ``input_tokens`` — so those are summed in.
    """
    input_tokens = (
        usage.input_tokens
        + (usage.cache_creation_input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
    )
    return LLMUsage(input_tokens=input_tokens, output_tokens=usage.output_tokens)


def _finish_reason_from(stop_reason: str | None) -> LLMFinishReason:
    if stop_reason is None:
        return LLMFinishReason.OTHER
    return _STOP_REASON_MAP.get(stop_reason, LLMFinishReason.OTHER)


def _normalize_error(exc: Exception) -> LLMProviderError:
    """Translate any exception the SDK (or our own timeout wrapper) can
    raise into exactly one of the six MODEL_PROVIDER.md §13 categories.
    Never lets a raw SDK exception escape this module.

    Anthropic's SDK gives typed exception subclasses per category
    (unlike Gemini's single ``APIError`` with a numeric ``.code`` to
    switch on) — normalizing here is a direct isinstance dispatch, no
    status-code table needed.
    """
    if isinstance(exc, TimeoutError):
        return LLMTimeoutError(f"Claude did not respond within {_REQUEST_TIMEOUT_SECONDS}s.")
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMTimeoutError(str(exc))
    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return LLMAuthenticationError(str(exc))
    if isinstance(exc, anthropic.RateLimitError):
        return LLMRateLimitError(str(exc))
    if isinstance(
        exc,
        anthropic.BadRequestError
        | anthropic.NotFoundError
        | anthropic.UnprocessableEntityError
        | anthropic.RequestTooLargeError,
    ):
        return LLMInvalidRequestError(str(exc))
    if isinstance(exc, anthropic.InternalServerError | anthropic.OverloadedError):
        return LLMProviderUnavailableError(str(exc))
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMNetworkError(str(exc))
    if isinstance(exc, httpx.TimeoutException):
        return LLMTimeoutError(str(exc))
    if isinstance(exc, httpx.HTTPError):
        return LLMNetworkError(str(exc))
    return LLMProviderUnavailableError(str(exc))
