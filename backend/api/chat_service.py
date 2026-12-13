"""Shared chat orchestration.

The one code path both ``POST /api/v1/chat`` and the ``/ws`` streaming
endpoint funnel through (Task 5: "not a second implementation with
duplicated logic"). Handles budget enforcement, conversation-history
read/append, calling the provider, and — implicitly, by simply not
catching them — normalized-error propagation, identically for both
transports. Only the transport-appropriate provider method differs:
``generate()`` for one complete response, ``stream()`` for incremental
chunks.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing

from backend.core.interfaces import (
    ConversationTurn,
    IConversationMemory,
    ILLMProvider,
    LLMChunk,
    LLMMessage,
    LLMResponse,
)
from backend.core.persona import PERSONA
from backend.services.budget import BudgetGuard


def _build_messages(history: list[ConversationTurn], user_message: str) -> list[LLMMessage]:
    """Both transports get the SAME leading persona message.

    This path had no system message at all before the persona existed,
    which mattered more than it sounds: the Agent layer routes anything
    needing no tool — greetings, questions, ordinary conversation — to
    ``stream_reply`` below, so this is where most chat actually lands and
    where a toneless assistant was most audible. Sent as a normal
    ``role="system"`` message because both providers already lift those
    into their native system slot (``_split_messages`` in
    ``backend/providers/gemini.py`` and ``anthropic.py``), so no
    provider-specific handling is needed here.
    """
    return [
        LLMMessage(role="system", content=PERSONA),
        *(LLMMessage(role=turn.role, content=turn.content) for turn in history),
        LLMMessage(role="user", content=user_message),
    ]


async def generate_reply(
    *,
    provider: ILLMProvider,
    budget: BudgetGuard,
    memory: IConversationMemory,
    session_id: str | None,
    user_message: str,
) -> LLMResponse:
    """One non-streaming turn — used by ``POST /api/v1/chat``.

    ``session_id=None`` means no conversation history is read or
    appended: a stateless, single-turn call. The REST endpoint has no
    session concept (unlike the WS connection, which IS the session —
    see ``backend/api/routes.py``), so this is the correct behavior for
    it, not a missing feature.
    """
    budget.check_request_allowed()
    history = await memory.get_history(session_id) if session_id else []
    messages = _build_messages(history, user_message)

    response = await provider.generate(messages)

    budget.record_usage(response.usage)
    if session_id:
        await memory.append_turn(session_id, "user", user_message)
        await memory.append_turn(session_id, "assistant", response.text)
    return response


async def stream_reply(
    *,
    provider: ILLMProvider,
    budget: BudgetGuard,
    memory: IConversationMemory,
    session_id: str,
    user_message: str,
    enforce_request_limit: bool = True,
) -> AsyncGenerator[LLMChunk, None]:
    """One streaming turn — used by the ``/ws`` endpoint.

    Wraps the provider's stream in ``contextlib.aclosing`` so that if
    *this* generator is abandoned early (the WS route does exactly that
    on client disconnect or send failure — see ``build_ws_router``),
    the provider's underlying stream is guaranteed to be closed too,
    cancelling the in-flight Gemini call rather than leaking it. A bare
    ``async for`` without ``aclosing`` does NOT close the generator it
    iterates when exited via an exception or an early break/GeneratorExit
    — this is a real Python async-generator footgun, not paranoia.

    Conversation turns are appended only after the stream completes
    successfully; a failed or abandoned generation records nothing, so
    a retry starts clean rather than replaying a broken exchange.

    ``enforce_request_limit`` (Phase 2E): normally True — this call is a
    turn and consumes a per-minute rate slot. The Agent layer sets it False
    for the streamed *continuation* of a turn whose non-streaming decision
    pass already counted the rate slot (see ``backend/api/routes.py``); that
    call's token usage is STILL recorded against the daily budget, it just
    doesn't double-count one user turn as two requests against the rolling
    per-minute limit (which would halve the effective conversational rate).
    """
    if enforce_request_limit:
        budget.check_request_allowed()
    history = await memory.get_history(session_id)
    messages = _build_messages(history, user_message)

    accumulated: list[str] = []
    done_chunk: LLMChunk | None = None
    async with aclosing(provider.stream(messages)) as chunks:
        async for chunk in chunks:
            if chunk.done:
                # HOLD the terminal chunk — don't signal completion yet.
                done_chunk = chunk
                if chunk.usage is not None:
                    budget.record_usage(chunk.usage)
                continue
            if chunk.text:
                accumulated.append(chunk.text)
            yield chunk

    # Persist the turn BEFORE emitting "done", so a client that disconnects
    # (or an app that shuts down) the instant it sees completion cannot race
    # the write and lose the turn. Found live in the Phase 3 persistence test:
    # appending AFTER "done" let TestClient's shutdown close the database
    # mid-append, rolling the turn back. A stream ABANDONED mid-way (before
    # done) still records nothing — the appends are past the loop, so a
    # GeneratorExit during streaming skips them (retry starts clean).
    await memory.append_turn(session_id, "user", user_message)
    await memory.append_turn(session_id, "assistant", "".join(accumulated))

    if done_chunk is not None:
        yield done_chunk
