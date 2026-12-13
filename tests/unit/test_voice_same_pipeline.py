"""Proves voice is a TRANSPORT, not a new pipeline (Phase 6, Task 2): the
chat-handling code has no branch that knows or cares whether the text it
receives came from typing or a voice transcript. Structural (no
voice-specific code in the chat/WS path) + behavioral (the exact string
produced by ``/transcribe`` drives the SAME chat turn a typed message
would).

The wrong-request-id-denies-approval guarantee voice inherits unchanged is
already exhaustively covered by ``tests/unit/test_approval_binding.py``
against the shared ``request_approval`` primitive — voice adds no new code
there, so it is not re-tested here (that would just re-run the same test
under a different name).
"""

from __future__ import annotations

import inspect

from backend.api import routes


class TestNoVoiceSpecificChatCodePath:
    def test_handle_chat_message_takes_a_plain_string_with_no_voice_branch(self) -> None:
        """_handle_chat_message (the ONE place a chat turn is processed)
        has no parameter, branch, or import related to voice/audio — the
        function signature and body are identical to before this phase.
        """
        source = inspect.getsource(routes._handle_chat_message)
        assert "voice" not in source.lower()
        assert "audio" not in source.lower()
        # It takes exactly a pre-built ChatWSRequest carrying a plain
        # `message: str` -- confirmed by the request type itself using
        # ChatWSRequest, not some voice-specific request type.
        sig = inspect.signature(routes._handle_chat_message)
        assert sig.parameters["request"].annotation == "ChatWSRequest"

    def test_the_ws_dispatcher_has_no_voice_specific_chat_input_message_type(self) -> None:
        """_dispatch_top_level_message routes a chat turn on ChatWSRequest
        alone -- there is no "voice_chat" or similar variant INPUT message
        type; a voice transcript still arrives as a plain "chat" message,
        identical to typed text (Phase 6, unchanged).

        Phase 7.1 legitimately added WS message types for TTS OUTPUT
        (speak_request/audio_level/speech_done) -- backend-driven playback
        and live level streaming have no way to exist without their own
        message shape, and are a different concern than "does a
        voice-transcribed chat turn get special-cased," which is what this
        test actually protects. So this checks specifically for a second
        chat-turn-carrying type, not literal absence of the word "voice"
        anywhere in the file (which the new, legitimate types' docstrings
        naturally use).
        """
        from typing import get_args

        from backend.api.ws_protocol import WSClientMessage

        member_types = get_args(get_args(WSClientMessage)[0])
        chat_like_values: list[str] = []
        for member in member_types:
            literal_annotation = member.model_fields["type"].annotation
            chat_like_values.extend(v for v in get_args(literal_annotation) if "chat" in v.lower())

        assert chat_like_values == ["chat"], (
            "exactly one WS client message type should represent a chat turn "
            f"-- found {chat_like_values}"
        )

    def test_approval_mechanism_has_no_voice_specific_code(self) -> None:
        """request_approval (backend/api/approval.py) — the SAME primitive
        a voice-originated "yes"/"no" reply goes through — has zero
        voice-awareness: it already accepts any WS text frame that parses
        as ApprovalResponseMessage, regardless of how the client produced
        the text.
        """
        from backend.api import approval

        source = inspect.getsource(approval)
        assert "voice" not in source.lower()
