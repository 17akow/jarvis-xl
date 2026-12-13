"""The always-on voice assistant's wiring (Phase 11).

Hermetic: a fake voice manager, a fake orchestrator and an in-memory
conversation store. What is worth asserting here is not that the pieces
exist but that the DECISIONS hold — which engine hears Uzbek, what happens
to a spoken command with nobody connected to approve it, and whether "always
speak Uzbek" actually survives to the next thing said.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from backend.core.interfaces import (
    FactRecord,
    ToolApprovalRequest,
    TranscriptionResult,
)
from backend.memory.conversation import InMemoryConversationMemory
from backend.services.budget import BudgetGuard
from backend.services.voice_service import (
    LANGUAGE_PREFERENCE_SUBJECT,
    VOICE_SESSION_ID,
    VoiceService,
    _names_jarvis,
    _to_wav,
)


class RecordingVoice:
    """An IVoice that records how it was called."""

    def __init__(self, transcript: str = "what time is it") -> None:
        self._transcript = transcript
        self.transcribe_languages: list[str | None] = []
        self.transcribe_prompts: list[str | None] = []
        self.spoken: list[tuple[str, str | None]] = []
        self.stop_calls = 0

    async def transcribe(
        self, audio_bytes: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> TranscriptionResult:
        self.transcribe_languages.append(language)
        self.transcribe_prompts.append(prompt)
        return TranscriptionResult(text=self._transcript, language=language)

    async def synthesize(self, text: str, *, language: str | None = None) -> bytes:
        return b""

    async def speak_and_play(self, text: str, *, language: str | None = None) -> Any:
        """An async GENERATOR, like the real one — a coroutine returning a
        generator would be silently swallowed by the service's own
        "speaking must never break a turn" guard, and the test would pass
        while nothing was ever spoken."""
        self.spoken.append((text, language))
        return
        yield  # pragma: no cover - unreachable; makes this a generator function

    def stop_speaking(self) -> None:
        self.stop_calls += 1


@dataclass
class _Outcome:
    text: str | None


class StubOrchestrator:
    def __init__(self, reply: str = "It is four o'clock, sir.") -> None:
        self._reply = reply
        self.messages: list[str] = []
        self.approval_callback: Any = None

    async def run_turn(self, **kwargs: Any) -> _Outcome:
        self.messages.append(kwargs["user_message"])
        self.approval_callback = kwargs["approval_callback"]
        return _Outcome(text=self._reply)


class StubMemory:
    def __init__(self, language: str | None = None) -> None:
        self._language = language

    async def recall(self, **kwargs: Any) -> list[FactRecord]:
        if self._language is None:
            return []
        return [_fact(self._language)]


def _fact(value: str) -> Any:
    """A FactRecord-shaped object — only ``.value`` is read here."""

    @dataclass
    class _F:
        value: str

    return _F(value=value)


def _build(
    *, transcript: str = "what time is it", language: str | None = None
) -> tuple[VoiceService, RecordingVoice, StubOrchestrator]:
    voice = RecordingVoice(transcript)
    orchestrator = StubOrchestrator()
    service = VoiceService(
        voice=voice,  # type: ignore[arg-type]
        orchestrator=orchestrator,  # type: ignore[arg-type]
        providers={"gemini": object()},  # type: ignore[dict-item]
        budgets={"gemini": BudgetGuard("gemini")},
        conversation=InMemoryConversationMemory(),
        memory=StubMemory(language),  # type: ignore[arg-type]
        provider_name="gemini",
    )
    return service, voice, orchestrator


class TestTheSpokenTurn:
    async def test_a_command_reaches_the_agent_and_the_reply_is_spoken(self) -> None:
        service, voice, orchestrator = _build()
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001

        assert orchestrator.messages == ["what time is it"]
        assert voice.spoken == [("It is four o'clock, sir.", None)]

    async def test_captured_noise_that_is_not_speech_says_nothing(self) -> None:
        """The loop captures on a loudness threshold, so a door closing can
        reach here. Answering it would make every passing noise a
        conversation."""
        service, voice, orchestrator = _build(transcript="   ")
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001

        assert orchestrator.messages == []
        assert voice.spoken == []

    async def test_the_turn_joins_the_durable_conversation(self) -> None:
        """Spoken and typed turns share one thread, so asking by voice and
        following up by text is a single conversation."""
        service, _, _ = _build()
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001

        history = await service._conversation.get_history(VOICE_SESSION_ID)  # noqa: SLF001
        assert [turn.role for turn in history] == ["user", "assistant"]


class TestApprovalWithNobodyToAsk:
    async def test_a_tool_needing_approval_is_denied(self) -> None:
        """The prompt lives on a WebSocket, and a spoken command can arrive
        with nothing connected. The absence of a yes is never a yes — the
        same fail-secure rule a timeout already gets.
        """
        service, _, orchestrator = _build()
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001

        request = ToolApprovalRequest(
            tool="filesystem_write", operation="delete", target="/tmp/x", reason="asked"
        )
        assert await orchestrator.approval_callback(request) is False


class TestRememberedLanguage:
    async def test_no_stored_preference_means_auto_detect(self) -> None:
        service, voice, _ = _build(language=None)
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        assert voice.transcribe_languages == [None]

    async def test_a_stored_preference_selects_the_transcription_engine(self) -> None:
        """This is the load-bearing consequence: "uz" is what routes the
        clip to the cloud ear, because the local model cannot do Uzbek."""
        service, voice, _ = _build(language="uz")
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        assert voice.transcribe_languages == ["uz"]

    async def test_the_reply_is_spoken_in_the_remembered_language(self) -> None:
        service, voice, _ = _build(language="uz")
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        assert voice.spoken[0][1] == "uz"

    async def test_the_preference_is_read_per_turn_not_cached(self) -> None:
        """ "From now on speak Uzbek" has to take effect on the NEXT thing
        said, not the next restart."""
        service, voice, _ = _build(language=None)
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        service._memory = StubMemory("uz")  # type: ignore[assignment]  # noqa: SLF001
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        assert voice.transcribe_languages == [None, "uz"]

    def test_the_subject_matches_what_the_agent_is_told_to_write(self) -> None:
        """The agent stores the preference under a literal subject string in
        its system prompt. If these two ever drift, the preference is
        written and never read — silently."""
        from backend.agents.general import _TOOL_AND_SECURITY_RULES

        assert f'"{LANGUAGE_PREFERENCE_SUBJECT}"' in _TOOL_AND_SECURITY_RULES


class TestConfirmingABareName:
    """The second stage of wake detection.

    The wake model cannot hear a bare "jarvis" from most voices without
    also hearing it in "javascript" (see the sweep in
    ``backend/managers/wake_word.py``), so a weak score is settled by
    transcribing the audio instead. These are the two halves of that: what
    counts as the name, and the rule that the check stays local.
    """

    def test_the_name_is_recognised_through_a_rough_transcript(self) -> None:
        """One word out of two seconds, with no sentence around it — the
        tiny model lands NEAR the name far more often than on it, and
        demanding the exact spelling would discard most real wakes."""
        for heard in ("jarvis", "Jarvis.", "Jarvis?", "jervis", "javis", "jarviss", "Hey Jarvis"):
            assert _names_jarvis(heard), heard

    def test_words_the_wake_model_itself_confuses_are_rejected(self) -> None:
        """These are not hypothetical: "javascript" scored 0.198 in the
        sweep — higher than four voices saying the actual wake word — so
        this matcher is the only thing standing between it and a wake."""
        for heard in (
            "javascript",
            "I was writing some JavaScript",
            "harvest the service records",
            "java",
            "the service is down",
            "",
            "   ",
        ):
            assert not _names_jarvis(heard), heard

    def test_short_tokens_never_match(self) -> None:
        """Below five letters the similarity ratio stops discriminating —
        "java" scores 0.60 against the name, which is uncomfortably close
        to nothing at all."""
        assert not _names_jarvis("jar")
        assert not _names_jarvis("jav")

    def test_the_name_inside_a_sentence_is_not_a_bare_name(self) -> None:
        """The prompt that makes the decoder hear the name will also read
        it into audio that merely rhymes — measured: "java and python"
        came back as "Jarvis and Python.". A real bare name arrives alone,
        because the candidate is triggered by the speaker STOPPING."""
        assert not _names_jarvis("Jarvis and Python.")
        assert not _names_jarvis("Harvis the Service Records.")
        assert not _names_jarvis("tell jarvis to open the garage door")

    async def test_the_check_transcribes_locally_never_via_the_cloud(self) -> None:
        """A candidate is not yet a wake, and "audio only leaves this
        machine after the wake word fires" is the entire privacy argument
        for leaving the microphone open. Decoding as English is what pins
        this to the local engine — a remembered "uz" would route it to the
        cloud ear."""
        service, voice, _ = _build(transcript="jarvis", language="uz")
        confirmed = await service._was_the_name_spoken(  # noqa: SLF001
            np.zeros(16000, dtype=np.int16)
        )
        assert confirmed
        assert voice.transcribe_languages == ["en"]

    async def test_the_decoder_is_told_which_word_to_listen_for(self) -> None:
        """Without the prompt the local model hears the bare name for 2 of
        8 voices; with it, 8 of 8. It is the difference between this path
        working and not."""
        service, voice, _ = _build(transcript="jarvis")
        await service._was_the_name_spoken(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        assert voice.transcribe_prompts == ["Jarvis."]

    async def test_an_ordinary_spoken_turn_is_never_prompted(self) -> None:
        """The prompt is a thumb on the scale, correct only where the
        caller can reject a wrong answer. A real command is open dictation
        and must be decoded clean."""
        service, voice, _ = _build()
        await service._handle_command(np.zeros(16000, dtype=np.int16))  # noqa: SLF001
        assert voice.transcribe_prompts == [None]

    async def test_a_candidate_that_was_not_the_name_is_refused(self) -> None:
        service, _, _ = _build(transcript="I was writing some javascript")
        assert not await service._was_the_name_spoken(  # noqa: SLF001
            np.zeros(16000, dtype=np.int16)
        )


class TestWavEncoding:
    def test_captured_audio_becomes_a_real_wav(self) -> None:
        import wave

        pcm = (np.arange(1600, dtype=np.int16) % 300).astype(np.int16)
        with wave.open(__import__("io").BytesIO(_to_wav(pcm)), "rb") as w:
            assert w.getnchannels() == 1
            assert w.getsampwidth() == 2
            assert w.getframerate() == 16000
            assert w.getnframes() == len(pcm)
