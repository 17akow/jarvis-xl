"""Google Gemini provider adapter.

The **only** file in this codebase allowed to import ``google.genai``
(enforced by ``tests/unit/test_provider_boundary.py``) — per
MODEL_PROVIDER.md §19 ("Provider changes must not affect agents") and
this phase's explicit instruction, no Gemini-specific type, exception,
or vocabulary may leak past this module. Every public method takes and
returns only the normalized types from ``backend.core.interfaces``
and raises only ``backend.core.llm_exceptions`` types.

Gemini is docs/MODEL_PROVIDER.md §8's named primary provider
("Recommended for: General reasoning, Coding, Large context,
Multimodal tasks") and §9 recommends it for conversation specifically —
matching this phase's one-provider chat use case.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any, cast

import httpx
from google import genai
from google.genai import errors, types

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
from backend.core.llm_retry import parse_retry_after, with_rate_limit_retry
from backend.providers.models import FLASH
from backend.security.secrets import get_api_key
from backend.services.budget import PROVIDER_LIMITS

# The key this provider is registered under everywhere else in the
# codebase: backend/security/secrets.py (keychain), backend/services/budget.py
# (PROVIDER_LIMITS), the provider lookup dict in backend/bootstrap.py.
PROVIDER_NAME = "gemini"

# The model now lives in backend/providers/models.py, shared with the four
# other Gemini adapters — it was hardcoded in all five, so when Google
# retired gemini-2.5-flash they broke together and had to be fixed
# together. That file also records the measurement behind the current
# choice, including why it REVERSES the pin this comment used to argue
# for. Flash remains the cost-conscious tier (backend/services/budget.py's
# "choose conservative defaults" applies here too — this is the paid API).
#
# Still live-verified on the current model, since these are the paths that
# would break silently if it changed: function calling, and the
# thought_signature echo-back for thinking models (see _split_agent_turns).
_DEFAULT_MODEL = FLASH
_REQUEST_TIMEOUT_SECONDS = 30.0
_CHUNK_TIMEOUT_SECONDS = 15.0

_FINISH_REASON_MAP: dict[types.FinishReason, LLMFinishReason] = {
    types.FinishReason.STOP: LLMFinishReason.COMPLETE,
    types.FinishReason.MAX_TOKENS: LLMFinishReason.MAX_TOKENS,
    types.FinishReason.SAFETY: LLMFinishReason.SAFETY,
    types.FinishReason.PROHIBITED_CONTENT: LLMFinishReason.SAFETY,
    types.FinishReason.SPII: LLMFinishReason.SAFETY,
    types.FinishReason.BLOCKLIST: LLMFinishReason.SAFETY,
}


class GeminiProvider(ILLMProvider):
    """``ILLMProvider`` implementation backed by the ``google-genai`` SDK."""

    def __init__(self) -> None:
        self._client: genai.Client | None = None

    async def initialize(self) -> None:
        """Build the SDK client using the key from the OS keychain.

        Raises ``backend.security.secrets.MissingAPIKeyError`` (not
        caught/normalized here — this is a startup-time configuration
        failure, not a per-request provider error) if no key is stored.
        """
        api_key = get_api_key(PROVIDER_NAME)
        self._client = genai.Client(api_key=api_key)

    async def generate(self, messages: list[LLMMessage]) -> LLMResponse:
        client = self._require_client()
        contents, system_instruction = _split_messages(messages)

        async def once() -> types.GenerateContentResponse:
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=_DEFAULT_MODEL,
                        # cast: a plain list[types.Content] is a valid runtime
                        # ContentListUnion (the SDK's own public alias for this
                        # parameter), but mypy's list generic is invariant, so a
                        # concretely-typed list doesn't statically unify with the
                        # wider union without this hint. Zero runtime effect.
                        contents=cast("types.ContentListUnion", contents),
                        config=_config(system_instruction),
                    ),
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                raise _normalize_error(exc) from exc

        response = await with_rate_limit_retry(once, provider=PROVIDER_NAME)

        usage = _usage_from(response.usage_metadata)
        finish_reason = _finish_reason_from(response) or LLMFinishReason.OTHER
        return LLMResponse(
            text=response.text or "",
            usage=usage,
            finish_reason=finish_reason,
            model=_DEFAULT_MODEL,
            provider="gemini",
        )

    async def stream(self, messages: list[LLMMessage]) -> AsyncGenerator[LLMChunk, None]:
        client = self._require_client()
        contents, system_instruction = _split_messages(messages)
        async def open_stream() -> AsyncIterator[types.GenerateContentResponse]:
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content_stream(
                        model=_DEFAULT_MODEL,
                        contents=cast("types.ContentListUnion", contents),
                        config=_config(system_instruction),
                    ),
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                raise _normalize_error(exc) from exc

        try:
            # Only the OPENING call is retried. A 429 arrives before any
            # token does, so retrying it is invisible; retrying after
            # chunks have already been yielded would repeat text the owner
            # has read (or heard) — the caller has no way to un-say it.
            response_iter = await with_rate_limit_retry(open_stream, provider=PROVIDER_NAME)

            usage: LLMUsage | None = None
            finish_reason: LLMFinishReason | None = None
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        response_iter.__anext__(), timeout=_CHUNK_TIMEOUT_SECONDS
                    )
                except StopAsyncIteration:
                    break

                if chunk.usage_metadata is not None:
                    usage = _usage_from(chunk.usage_metadata)
                candidate_finish = _finish_reason_from(chunk)
                if candidate_finish is not None:
                    finish_reason = candidate_finish

                text = chunk.text or ""
                if text:
                    yield LLMChunk(text=text)

            yield LLMChunk(
                text="",
                done=True,
                usage=usage or LLMUsage(input_tokens=0, output_tokens=0),
                finish_reason=finish_reason or LLMFinishReason.OTHER,
            )
        except LLMProviderError:
            raise
        except Exception as exc:
            raise _normalize_error(exc) from exc

    async def generate_with_tools(
        self, conversation: list[AgentTurn], tools: list[LLMToolSpec]
    ) -> LLMToolResponse:
        """One non-streaming generation with tools, via Gemini function
        calling. Automatic function calling is DISABLED — the SDK returns
        the model's ``function_call`` parts for the Agent to route through
        the Tool Manager, rather than the SDK executing anything itself
        (which it could not do safely anyway: these are declarations, not
        Python callables, and every call must pass the Policy Engine).
        """
        client = self._require_client()
        contents, system_instruction = _split_agent_turns(conversation)

        async def once() -> types.GenerateContentResponse:
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=_DEFAULT_MODEL,
                        contents=cast("types.ContentListUnion", contents),
                        config=_tool_config(system_instruction, tools),
                    ),
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                raise _normalize_error(exc) from exc

        # The agent loop calls this once per step, so a rate limit here
        # abandons a turn that may already have executed a tool. Worth the
        # retry more than the plain paths, not less.
        response = await with_rate_limit_retry(once, provider=PROVIDER_NAME)

        text, calls = _parse_tool_response(response)
        usage = _usage_from(response.usage_metadata)
        finish_reason = _finish_reason_from(response) or LLMFinishReason.OTHER
        return LLMToolResponse(text=text, calls=calls, usage=usage, finish_reason=finish_reason)

    async def health_check(self) -> dict[str, Any]:
        try:
            client = self._require_client()
            await asyncio.wait_for(
                client.aio.models.list(config=types.ListModelsConfig(page_size=1)),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - health check reports, never raises
            return {
                "status": "unhealthy",
                "provider": PROVIDER_NAME,
                "error": str(_normalize_error(exc)),
            }
        return {"status": "healthy", "provider": PROVIDER_NAME}

    def _require_client(self) -> genai.Client:
        """Raises ``LLMProviderUnavailableError`` (not a bare
        ``RuntimeError``) if ``initialize()`` was never called or failed
        — e.g. this provider's key was never configured while another
        provider's was (see ``backend/bootstrap.py``'s per-provider
        initialize handling). Using the normalized exception type here
        means both ``generate()``/``stream()`` (via their existing
        error-normalization ``except`` clauses) and ``health_check()``
        (above) handle "never initialized" the same way they handle any
        other provider-unavailable condition, with no special-casing
        needed at the call sites in ``backend/api/routes.py``.
        """
        if self._client is None:
            raise LLMProviderUnavailableError(
                "GeminiProvider.initialize() was never called or failed; no API key configured?"
            )
        return self._client


def _config(system_instruction: str | None) -> types.GenerateContentConfig:
    """Shared generation config for both generate() and stream().

    ``max_output_tokens`` is set from this provider's entry in
    ``backend.services.budget.PROVIDER_LIMITS`` so the per-request token
    cap is actually enforced by the provider, not just checked after
    the fact.
    """
    return types.GenerateContentConfig(
        system_instruction=system_instruction,
        max_output_tokens=PROVIDER_LIMITS[PROVIDER_NAME].max_output_tokens_per_request,
    )


def _split_messages(messages: list[LLMMessage]) -> tuple[list[types.Content], str | None]:
    """Split normalized messages into Gemini's shape: a `contents` list
    (using Gemini's "model" role, not "assistant") plus a separate
    system instruction string (Gemini has no "system" role in `contents`).
    """
    contents: list[types.Content] = []
    system_parts: list[str] = []
    for message in messages:
        if message.role == "system":
            system_parts.append(message.content)
            continue
        gemini_role = "model" if message.role == "assistant" else "user"
        contents.append(types.Content(role=gemini_role, parts=[types.Part(text=message.content)]))
    system_instruction = "\n".join(system_parts) if system_parts else None
    return contents, system_instruction


def _tool_config(
    system_instruction: str | None, tools: list[LLMToolSpec]
) -> types.GenerateContentConfig:
    """Generation config for the tool-calling path. Same token cap as the
    plain config; adds the function declarations and disables the SDK's
    automatic function calling so calls come back to the Agent unexecuted.
    ``parameters_json_schema`` takes the tool's raw JSON Schema directly
    (google-genai >= 2.x) — no manual ``types.Schema`` translation, so the
    Agent's provider-neutral JSON Schema is the single source of truth.
    """
    declarations = [
        types.FunctionDeclaration(
            name=spec.name,
            description=spec.description,
            parameters_json_schema=dict(spec.parameters),
        )
        for spec in tools
    ]
    return types.GenerateContentConfig(
        system_instruction=system_instruction,
        max_output_tokens=PROVIDER_LIMITS[PROVIDER_NAME].max_output_tokens_per_request,
        tools=[types.Tool(function_declarations=declarations)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )


def _split_agent_turns(
    conversation: list[AgentTurn],
) -> tuple[list[types.Content], str | None]:
    """Translate the normalized tool-loop conversation into Gemini's
    ``contents`` (plus a separate system instruction). Assistant tool-call
    turns become ``function_call`` parts on a ``model`` turn; tool results
    become ``function_response`` parts on a ``user`` turn (Gemini has no
    dedicated tool role — function responses ride a user turn).
    """
    contents: list[types.Content] = []
    system_parts: list[str] = []
    for turn in conversation:
        if isinstance(turn, LLMMessage):
            if turn.role == "system":
                system_parts.append(turn.content)
                continue
            role = "model" if turn.role == "assistant" else "user"
            contents.append(types.Content(role=role, parts=[types.Part(text=turn.content)]))
        elif isinstance(turn, AssistantToolCall):
            parts: list[types.Part] = []
            if turn.text:
                parts.append(types.Part(text=turn.text))
            for call in turn.calls:
                # Echo back the thought_signature Gemini attached to this call
                # (carried opaquely on the normalized call). Its thinking
                # models REQUIRE it on replay or reject the whole request 400.
                signature = call.opaque if isinstance(call.opaque, bytes) else None
                parts.append(
                    types.Part(
                        function_call=types.FunctionCall(name=call.name, args=dict(call.arguments)),
                        thought_signature=signature,
                    )
                )
            contents.append(types.Content(role="model", parts=parts))
        else:  # ToolResult
            payload = {"error": turn.content} if turn.is_error else {"result": turn.content}
            contents.append(
                types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                name=turn.name, response=payload
                            )
                        )
                    ],
                )
            )
    system_instruction = "\n".join(system_parts) if system_parts else None
    return contents, system_instruction


def _parse_tool_response(
    response: types.GenerateContentResponse,
) -> tuple[str, tuple[LLMToolCall, ...]]:
    """Pull text and function calls out of a response. Not using
    ``response.text`` — that convenience property is unreliable (warns /
    returns None) once ``function_call`` parts are present, which is
    exactly the case here. A candidate with no content (e.g. a SAFETY
    block) yields empty text and no calls.
    """
    calls: list[LLMToolCall] = []
    text_parts: list[str] = []
    candidate = response.candidates[0] if response.candidates else None
    parts = candidate.content.parts if candidate and candidate.content else None
    for index, part in enumerate(parts or []):
        if part.function_call is not None:
            fc = part.function_call
            calls.append(
                LLMToolCall(
                    # Gemini omits a per-call id; synthesize a stable one so
                    # the Agent can correlate a result back to a call.
                    id=fc.id or f"call_{index}",
                    name=fc.name or "",
                    arguments=dict(fc.args or {}),
                    # Carry the thinking-model signature opaquely so it can be
                    # echoed back verbatim when this call is replayed.
                    opaque=part.thought_signature,
                )
            )
        elif part.text:
            text_parts.append(part.text)
    return "".join(text_parts), tuple(calls)


def _usage_from(usage_metadata: types.GenerateContentResponseUsageMetadata | None) -> LLMUsage:
    """Normalize Gemini's usage metadata into input/output token counts.

    **Real bug found and fixed during the Phase 2A acceptance gate:**
    thinking-enabled Gemini models (the default for `gemini-flash-latest`
    at time of writing; live-reconfirmed true for `gemini-2.5-flash` too
    when the pinned model changed later) report reasoning as a *separate*
    ``thoughts_token_count``, distinct from ``candidates_token_count``
    (the visible completion) — but Google bills thinking tokens as
    output tokens. Counting only ``candidates_token_count`` silently
    undercounted real spend, sometimes drastically (observed live: 1
    visible token, 72 thinking tokens, for one short reply) — exactly
    the "discovered on a bill" failure mode Task 3 exists to prevent.
    Output tokens here are ``candidates_token_count + thoughts_token_count``,
    matching ``total_token_count - prompt_token_count``.
    """
    if usage_metadata is None:
        return LLMUsage(input_tokens=0, output_tokens=0)
    output_tokens = (usage_metadata.candidates_token_count or 0) + (
        usage_metadata.thoughts_token_count or 0
    )
    return LLMUsage(
        input_tokens=usage_metadata.prompt_token_count or 0,
        output_tokens=output_tokens,
    )


def _finish_reason_from(response: types.GenerateContentResponse) -> LLMFinishReason | None:
    if not response.candidates:
        return None
    native_reason = response.candidates[0].finish_reason
    if native_reason is None:
        return None
    return _FINISH_REASON_MAP.get(native_reason, LLMFinishReason.OTHER)


def _normalize_error(exc: Exception) -> LLMProviderError:
    """Translate any exception the SDK (or our own timeout wrapper) can
    raise into exactly one of the six MODEL_PROVIDER.md §13 categories.
    Never lets a raw SDK exception escape this module.
    """
    if isinstance(exc, TimeoutError):
        return LLMTimeoutError(f"Gemini did not respond within {_REQUEST_TIMEOUT_SECONDS}s.")
    if isinstance(exc, errors.APIError):
        code = exc.code
        message = exc.message or str(exc)
        if code in (401, 403):
            return LLMAuthenticationError(message)
        if code == 429:
            return LLMRateLimitError(message, retry_after=parse_retry_after(message))
        if code in (400, 404, 422):
            return LLMInvalidRequestError(message)
        return LLMProviderUnavailableError(message)
    if isinstance(exc, httpx.TimeoutException):
        return LLMTimeoutError(str(exc))
    if isinstance(exc, httpx.HTTPError):
        return LLMNetworkError(str(exc))
    return LLMProviderUnavailableError(str(exc))
