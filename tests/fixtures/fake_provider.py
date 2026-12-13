"""In-memory fake ILLMProvider — no network, ever.

Used by unit tests that exercise the provider *contract* (chat_service,
budget interplay, WS streaming disconnect/error handling) without
hitting a real API or even importing the Gemini SDK. Excluded from
mypy --strict (see pyproject.toml `[tool.mypy] exclude`) like the rest
of tests/fixtures/ — it's test infrastructure, not production code.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from backend.core.interfaces import (
    AgentTurn,
    ILLMProvider,
    LLMChunk,
    LLMFinishReason,
    LLMMessage,
    LLMResponse,
    LLMToolResponse,
    LLMToolSpec,
    LLMUsage,
)


class FakeProvider(ILLMProvider):
    def __init__(
        self,
        *,
        response_text: str = "fake response",
        input_tokens: int = 5,
        output_tokens: int = 5,
        chunks: list[str] | None = None,
        raise_error: Exception | None = None,
        raise_after_chunks: int = 0,
        raise_on_initialize: Exception | None = None,
        tool_responses: list[LLMToolResponse] | None = None,
        always_tool_call: LLMToolResponse | None = None,
    ) -> None:
        self.response_text = response_text
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.chunks = chunks if chunks is not None else [response_text]
        self.raise_error = raise_error
        self.raise_after_chunks = raise_after_chunks
        self.raise_on_initialize = raise_on_initialize
        self.initialize_called = False
        self.initialized_ok = False
        self.stream_closed = False
        self.received_messages: list[list[LLMMessage]] = []
        # Tool-calling script (Phase 2E). ``tool_responses`` is a queue
        # returned one-per-call from generate_with_tools(); once exhausted,
        # a plain final-text answer (no tool calls) is returned — which ends
        # the Agent loop. ``always_tool_call`` instead returns the SAME tool
        # call on every call (never exhausts) — used to test the iteration
        # ceiling and the in-loop budget guard against a runaway loop.
        self.tool_responses = list(tool_responses) if tool_responses else []
        self.always_tool_call = always_tool_call
        self.received_tool_conversations: list[list[AgentTurn]] = []
        self.received_tool_specs: list[list[LLMToolSpec]] = []

    async def initialize(self) -> None:
        self.initialize_called = True
        if self.raise_on_initialize is not None:
            self.initialized_ok = False
            raise self.raise_on_initialize
        self.initialized_ok = True

    async def generate(self, messages: list[LLMMessage]) -> LLMResponse:
        self.received_messages.append(messages)
        if self.raise_error is not None:
            raise self.raise_error
        return LLMResponse(
            text=self.response_text,
            usage=LLMUsage(input_tokens=self.input_tokens, output_tokens=self.output_tokens),
            finish_reason=LLMFinishReason.COMPLETE,
            model="fake-model",
            provider="fake",
        )

    async def stream(self, messages: list[LLMMessage]) -> AsyncGenerator[LLMChunk, None]:
        self.received_messages.append(messages)
        try:
            for index, text in enumerate(self.chunks):
                if self.raise_error is not None and index == self.raise_after_chunks:
                    raise self.raise_error
                yield LLMChunk(text=text)
            if self.raise_error is not None and self.raise_after_chunks >= len(self.chunks):
                raise self.raise_error
            yield LLMChunk(
                text="",
                done=True,
                usage=LLMUsage(input_tokens=self.input_tokens, output_tokens=self.output_tokens),
                finish_reason=LLMFinishReason.COMPLETE,
            )
        finally:
            # Runs on normal completion, on a raised error, AND on
            # GeneratorExit (i.e. when a consumer calls aclose() after
            # abandoning the generator, as the WS route does on client
            # disconnect) — a single flag tests can assert cleanup
            # actually happened in all three cases.
            self.stream_closed = True

    async def generate_with_tools(
        self, conversation: list[AgentTurn], tools: list[LLMToolSpec]
    ) -> LLMToolResponse:
        self.received_tool_conversations.append(list(conversation))
        self.received_tool_specs.append(list(tools))
        if self.raise_error is not None:
            raise self.raise_error
        if self.tool_responses:
            return self.tool_responses.pop(0)
        if self.always_tool_call is not None:
            return self.always_tool_call
        return LLMToolResponse(
            text=self.response_text,
            calls=(),
            usage=LLMUsage(input_tokens=self.input_tokens, output_tokens=self.output_tokens),
            finish_reason=LLMFinishReason.COMPLETE,
        )

    async def health_check(self) -> dict[str, object]:
        if not self.initialized_ok:
            return {"status": "unhealthy", "provider": "fake"}
        return {"status": "healthy", "provider": "fake"}
