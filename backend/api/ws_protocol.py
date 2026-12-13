"""WebSocket message protocol for streaming chat (2A Task 5, extended
2A2 Task 5 with the approval flow).

docs/API_SPECIFICATION.md §17 documents the ``/ws`` endpoint's
*purpose* but not a message shape. This module designs a minimal one,
since the docs don't specify one — stated here explicitly rather than
inventing silently.

Every message, both directions, is a small envelope:
``{"type": ..., "data": {...}}``. This shape is deliberately
forward-compatible: 2A predicted "the next phase's mid-request
approval flow" would need a new message type; 2A2 is that phase, and
adding ``approval_request``/``approval_response`` here required zero
changes to the envelope shape itself, or to how existing message types
are parsed — confirming the prediction. An existing client that
switches on ``type`` and ignores values it doesn't recognize keeps
working unmodified; see ``frontend/src/api/ws.ts`` for where that
"ignore unknown types" behavior actually lives (still true after this
addition — verified, not just assumed, per this phase's brief).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from backend.core.interfaces import LLMFinishReason

# --- Client -> Server ---------------------------------------------------


class ChatWSRequestData(BaseModel):
    message: str


class ChatWSRequest(BaseModel):
    """Start a new chat turn."""

    type: Literal["chat"]
    data: ChatWSRequestData


class ApprovalResponseData(BaseModel):
    approved: bool
    #: Must echo the ``request_id`` of the exact ``approval_request`` this
    #: answers (2B2 hardening, Task 0B). A missing/stale/mismatched id is
    #: rejected by ``backend/api/approval.py`` and treated as no answer
    #: (fail secure) — so an approval for one request can't answer another.
    #: Defaults to "" so a legacy/garbled response still parses (and then
    #: mismatches, i.e. is denied).
    request_id: str = ""


class ApprovalResponseMessage(BaseModel):
    """Answers a pending ``approval_request`` — the wait lives in
    ``backend/api/approval.py``, which validates ``data.request_id``
    against the request it sent. A message of this type arriving with no
    approval pending is treated as an invalid message like any other
    unexpected input (see ``routes.py``'s top-level dispatch).
    """

    type: Literal["approval_response"]
    data: ApprovalResponseData


class SpeakRequestData(BaseModel):
    text: str
    language: str | None = None


class SpeakRequestMessage(BaseModel):
    """Requests the backend synthesize AND play ``text`` aloud through the
    system's own audio output (Phase 7.1), replacing the old client-side
    POST /synthesize + local ``<audio>`` playback flow. The client only
    decides WHETHER to send this — gated by the voice-out toggle exactly
    as before; nothing changes about muting (see
    ``backend/managers/voice_manager.py``'s module docstring). Once sent,
    the backend owns synthesis, playback, and level reporting entirely,
    replying on this same connection with ``audio_level`` messages as it
    plays and a final ``speech_done``.
    """

    type: Literal["speak_request"]
    data: SpeakRequestData


# ``live_start`` / ``live_stop`` used to live here (Phase 8): the client
# asked the backend to open a real-time Gemini Live audio session. Removed
# in Phase 12 along with the session itself — nothing could start one after
# the HUD's Live button went, and the always-on loop's follow-up window and
# barge-in now give hands-free continuous conversation on the ordinary
# governed path. Keeping a second route to tools alive for a feature no UI
# could reach was security surface with no user.
#
# ``live_state`` and ``live_transcript`` (below, server -> client) STAY.
# They were always shared with the always-on voice loop rather than owned
# by Live sessions — see ``backend/services/voice_service.py``'s
# ``_HUD_STATE``. The names are historical; what they report now is the
# wake-word loop.


WSClientMessage = Annotated[
    ChatWSRequest | ApprovalResponseMessage | SpeakRequestMessage,
    Field(discriminator="type"),
]
_client_message_adapter: TypeAdapter[WSClientMessage] = TypeAdapter(WSClientMessage)


def parse_client_message(raw: str) -> WSClientMessage:
    """Parse and validate an incoming client message against the
    discriminated union above. Raises ``pydantic.ValidationError`` for
    anything malformed or of an unrecognized ``type`` — callers turn
    that into an ``ErrorMessage`` (or, during an active approval wait,
    treat it as a denial — see routes.py).
    """
    return _client_message_adapter.validate_json(raw)


# --- Server -> Client -----------------------------------------------------


class SessionMessageData(BaseModel):
    session_id: str


class SessionMessage(BaseModel):
    """Sent once, immediately on connect (Phase 3): tells the client the
    durable session id this connection is bound to — a resumed one if the
    client supplied a known ``?session_id=``, otherwise a freshly minted one.
    The client persists it and re-sends it on the next connection so the
    conversation continues after a restart. Distinct from the correlation id
    (a per-request trace); see ``backend/core/logging.py``.
    """

    type: Literal["session"] = "session"
    data: SessionMessageData


class StartMessageData(BaseModel):
    """``notice``: set only when this turn proceeded after an approval
    *timeout* (falling back to the default provider) — not set for an
    explicit user denial, since that was the user's own deliberate
    choice and doesn't need re-announcing. ``None`` in every other case.
    """

    notice: str | None = None


class StartMessage(BaseModel):
    """Sent once, immediately before the first token — lets the client
    show a "generating..." state.
    """

    type: Literal["start"] = "start"
    data: StartMessageData = StartMessageData()


class TokenMessageData(BaseModel):
    text: str


class TokenMessage(BaseModel):
    """One incremental delta of the response, as the model generates it."""

    type: Literal["token"] = "token"
    data: TokenMessageData


class UsageData(BaseModel):
    input_tokens: int
    output_tokens: int


class DoneMessageData(BaseModel):
    provider: str
    usage: UsageData
    finish_reason: LLMFinishReason


class DoneMessage(BaseModel):
    """Sent once, after the last token. No full response text — the
    client has already accumulated it from the `token` messages.
    ``provider`` names which provider actually answered (relevant now
    that there are two).
    """

    type: Literal["done"] = "done"
    data: DoneMessageData


class ErrorMessageData(BaseModel):
    code: str
    message: str


class ErrorMessage(BaseModel):
    """Sent instead of `done` if the request failed — before or during
    streaming. Never carries a raw exception or stack trace
    (ERROR_HANDLING.md §20), only a normalized code + human-readable
    message, same as the REST error envelope's shape.
    """

    type: Literal["error"] = "error"
    data: ErrorMessageData


class ApprovalRequestData(BaseModel):
    """Generalized in 2B (Task 0) to serve BOTH approval callers — the
    provider-switch (2A2) and tool execution (2B) — so there is one
    approval mechanism, not two. ``kind`` tells the client which it is;
    ``title``/``reason``/``detail`` are what it renders. Old 2A2 fields
    (``provider``/``message_preview``) folded into this generic shape.
    """

    kind: Literal["provider_switch", "tool_execution"]
    title: str
    reason: str
    detail: str | None = None
    #: Unique per request (2B2 hardening, Task 0B). Set by
    #: ``backend/api/approval.py`` just before sending; the client must
    #: echo it in its ``approval_response``. Defaults to "" here because
    #: the primitive fills it in — callers build the message without it.
    request_id: str = ""


class ApprovalRequestMessage(BaseModel):
    """Sent when an action needs explicit per-request approval — the
    provider-switch suggestion (backend/services/router.py) or an L2/L3
    tool operation (backend/managers/tool_manager.py). The client replies
    with an ``approval_response``; the wait, timeout, and malformed/
    disconnect handling live in the shared ``backend/api/approval.py``
    primitive.
    """

    type: Literal["approval_request"] = "approval_request"
    data: ApprovalRequestData


class ToolResultData(BaseModel):
    """Carries the TOOLS.md §23 tool envelope (success or error) verbatim
    as an opaque dict — the frontend renders status/result/error without
    this protocol layer needing to re-model every tool's payload.
    """

    envelope: dict[str, object]


class ToolResultMessage(BaseModel):
    """The outcome of a ``/tool`` demo command (see routes.py). Phase 2B
    demonstration stand-in for the future Agent layer's tool dispatch.
    """

    type: Literal["tool_result"] = "tool_result"
    data: ToolResultData


class AudioLevelData(BaseModel):
    """8 real per-band amplitude levels (0.0-1.0), computed from the ACTUAL
    audio chunk currently playing through the backend's system audio
    output (Phase 7.1) — never a synthesized/decorative value. See
    ``backend/managers/voice_manager.py``'s module docstring for how these
    are measured and why 8 bands, not a single flat level.
    """

    levels: list[float]


class AudioLevelMessage(BaseModel):
    """Sent repeatedly (roughly every 100ms) while a ``speak_request`` is
    being synthesized and played, so the HUD's central visualization can
    react to real speech amplitude the same way it already reacts to real
    microphone amplitude while listening.
    """

    type: Literal["audio_level"] = "audio_level"
    data: AudioLevelData


class SpeechDoneData(BaseModel):
    pass


class SpeechDoneMessage(BaseModel):
    """Sent once after the last ``audio_level`` for a ``speak_request`` —
    ends the HUD's SPEAKING state, replacing what the removed client-side
    ``<audio>`` element's ``onended`` event used to signal.
    """

    type: Literal["speech_done"] = "speech_done"
    data: SpeechDoneData = SpeechDoneData()


class LiveTranscriptData(BaseModel):
    #: A transcript fragment. ``is_user`` = what the owner said (input
    #: transcription); otherwise what JARVIS said (output transcription).
    #: Both are shown in the HUD conversation. The user side is context
    #: only — an approval ANSWER never comes from a transcript (the
    #: request-ID-bound primitive stays the only approval path).
    text: str
    is_user: bool


class LiveTranscriptMessage(BaseModel):
    """A transcript fragment from an active Live session (Phase 8), so the
    HUD conversation shows spoken turns as text alongside the audio."""

    type: Literal["live_transcript"] = "live_transcript"
    data: LiveTranscriptData


class LiveStateData(BaseModel):
    #: One of: "listening" (mic open, user may speak), "thinking" (model
    #: generating), "speaking" (Charon audio playing), "ended" (session
    #: closed). Drives the HUD's primary status + central visualization,
    #: same states the discrete voice path already surfaces.
    state: Literal["listening", "thinking", "speaking", "ended"]


class LiveStateMessage(BaseModel):
    """The Live session's current state (Phase 8) — a coarse status for the
    HUD, distinct from the fine-grained ``audio_level`` amplitude stream
    (which is reused unchanged from Phase 7.1 to drive the visualization)."""

    type: Literal["live_state"] = "live_state"
    data: LiveStateData
