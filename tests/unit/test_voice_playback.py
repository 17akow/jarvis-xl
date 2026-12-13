"""Direct system audio output (Phase 7.1): moves TTS playback from the
frontend's <audio> element to the backend process itself, via
sounddevice, streaming real per-band amplitude levels back over the
existing WS so the HUD's central visualization keeps reacting to real
data instead of losing its source. See
backend/managers/voice_manager.py's module docstring for the full design
and how every constant here was actually measured, not guessed.

Phase 10 changed what "real" costs here. The old engine was free and
local-ish, so exercising playback against real synthesis was cheap enough
to sit in the fast suite. Charon is a rate-limited cloud call, so the
split is now explicit: the band maths, the PCM conversion and the whole
streaming playback path run hermetically against ``FakeTextToSpeech``
(which emits a REAL tone, not silence, so the FFT has genuine energy to
measure), and only the end-to-end proof against the real engine is marked
``integration``.
"""

from __future__ import annotations

import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from tests.fixtures.voice_fake import FakeTextToSpeech, FakeVoiceManager

from backend.api.routes import _handle_speak_request
from backend.api.ws_protocol import SpeakRequestData
from backend.core.interfaces import IVoice, SynthesisError
from backend.managers.voice_manager import (
    _N_BANDS,
    VoiceManager,
    _band_levels,
    _pcm_to_float32,
)
from backend.providers.gemini_tts import GeminiCharonTTS

_TEST_TEXT = "Good evening."


@pytest.fixture
async def fake_voice() -> VoiceManager:
    """The real manager and real playback, with a fake speaking engine —
    no network, no quota, real audio device.
    """
    manager = VoiceManager(Path(tempfile.mkdtemp()) / "voice-models", FakeTextToSpeech(seconds=0.3))
    await manager.initialize()
    return manager


@pytest.fixture
async def real_voice() -> VoiceManager:
    charon = GeminiCharonTTS()
    await charon.initialize()
    manager = VoiceManager(Path(tempfile.mkdtemp()) / "voice-models", charon)
    await manager.initialize()
    return manager


class TestBandLevelsArePureAndReal:
    def test_silence_produces_all_zero_levels(self) -> None:
        silence = np.zeros(4800, dtype=np.float32)
        levels = _band_levels(silence, sample_rate=48000)
        assert levels == [0.0] * _N_BANDS

    def test_a_real_tone_produces_a_nonzero_level_in_its_own_band(self) -> None:
        """A real 300Hz sine (low-frequency, like a voiced vowel) should
        register energy in the low bands -- proves the FFT/binning is
        wired correctly against a signal with a known, controlled
        frequency, not just "some numbers came out."
        """
        sr = 48000
        t = np.linspace(0, 0.1, int(sr * 0.1), endpoint=False)
        tone = np.sin(2 * np.pi * 300 * t).astype(np.float32) * 20.0
        levels = _band_levels(tone, sample_rate=sr)
        assert len(levels) == _N_BANDS
        assert all(0.0 <= level <= 1.0 for level in levels)
        assert levels[0] > 0.0

    def test_a_too_short_chunk_returns_all_zero_rather_than_crashing(self) -> None:
        tiny = np.array([0.1, 0.2], dtype=np.float32)
        assert _band_levels(tiny, sample_rate=48000) == [0.0] * _N_BANDS

    def test_levels_never_exceed_one_even_for_an_extreme_amplitude(self) -> None:
        loud = np.full(4800, 1.0, dtype=np.float32)
        levels = _band_levels(loud, sample_rate=48000)
        assert all(level <= 1.0 for level in levels)


class TestPcmConversionIsReal:
    """``_pcm_to_float32`` replaced the MP3 decoder in Phase 10. It is a
    pure function, so it is proven directly against known bytes rather
    than by synthesizing a clip over the network to look at its output —
    which is both faster and a stricter check, since the expected values
    here are exact.
    """

    def test_int16_pcm_maps_onto_the_scale_the_band_maths_expects(self) -> None:
        import struct

        pcm = struct.pack("<4h", 0, 16384, -16384, 32767)
        samples = _pcm_to_float32(pcm)

        assert samples.dtype == np.float32
        assert len(samples) == 4
        assert samples[0] == 0.0
        assert samples[1] == pytest.approx(0.5)
        assert samples[2] == pytest.approx(-0.5)
        assert samples[3] == pytest.approx(1.0, abs=1e-4)

    def test_an_odd_trailing_byte_is_dropped_rather_than_raising(self) -> None:
        """A truncated chunk is a transport artifact; half an int16 sample
        must not take the whole utterance down.
        """
        assert len(_pcm_to_float32(b"\x00\x40\x00\x40\x7f")) == 2
        assert len(_pcm_to_float32(b"\x7f")) == 0
        assert len(_pcm_to_float32(b"")) == 0


class TestStreamedPlaybackIsReal:
    """Real playback through sounddevice to the actual default output
    device (the one live-verified against the OS's own default in Phase
    7.1's design report), driven by a fake engine — makes real, brief,
    quiet sound during this test run.

    Hermetic on the network but NOT on the audio path: what Phase 10
    rewrote is how audio reaches the device (chunks as they arrive, not one
    finished array), and that is exactly what would break silently if only
    mocked.
    """

    async def test_yields_real_band_levels_while_actually_playing(
        self, fake_voice: VoiceManager
    ) -> None:
        all_levels = [
            levels async for levels in fake_voice.speak_and_play(_TEST_TEXT, language="en")
        ]

        assert len(all_levels) > 0
        for levels in all_levels:
            assert len(levels) == _N_BANDS
            assert all(0.0 <= level <= 1.0 for level in levels)
        # A real tone has SOME energy somewhere -- not every chunk is silent.
        assert any(any(level > 0.0 for level in levels) for levels in all_levels)

    async def test_engine_chunks_are_regrouped_into_fixed_windows(
        self, fake_voice: VoiceManager
    ) -> None:
        """The engine emits 3 chunks of 0.1s each; at _CHUNK_MS=100 that is
        ~3 windows. If playback simply forwarded engine chunks the count
        would track the transport instead of the clock — the thing the
        re-chunking exists to prevent.
        """
        levels = [chunk async for chunk in fake_voice.speak_and_play(_TEST_TEXT)]
        assert 2 <= len(levels) <= 5, (
            f"expected ~3 fixed windows for a 0.3s clip, got {len(levels)}"
        )

    async def test_empty_text_yields_nothing_and_never_touches_audio(
        self, fake_voice: VoiceManager
    ) -> None:
        all_levels = [levels async for levels in fake_voice.speak_and_play("   ", language="en")]
        assert all_levels == []


@pytest.mark.integration
class TestSpeakAndPlayIsRealEndToEnd:
    """The same path against the REAL Charon engine — real synthesis, real
    playback. Marked integration because every run costs rate-limited
    quota; the hermetic class above is what guards the logic on every
    commit.
    """

    async def test_a_real_charon_utterance_plays_and_reports_levels(
        self, real_voice: VoiceManager
    ) -> None:
        all_levels = [
            levels async for levels in real_voice.speak_and_play(_TEST_TEXT, language="en")
        ]
        assert len(all_levels) > 0
        assert any(any(level > 0.0 for level in levels) for levels in all_levels)


class TestHandleSpeakRequestOverWs:
    """Hermetic: uses FakeVoiceManager (no real audio/network) to verify
    the WS-facing message flow -- audio_level per yielded chunk, then
    exactly one speech_done, even on failure.
    """

    def _build_app(self, voice: IVoice) -> FastAPI:
        app = FastAPI()

        @app.websocket("/ws-speak-test")
        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            await _handle_speak_request(
                websocket, SpeakRequestData(text=_TEST_TEXT, language="en"), voice=voice
            )

        return app

    def test_sends_one_audio_level_per_yielded_chunk_then_speech_done(self) -> None:
        voice = FakeVoiceManager(speak_levels=[[0.1] * 8, [0.2] * 8, [0.3] * 8])
        app = self._build_app(voice)
        with TestClient(app).websocket_connect("/ws-speak-test") as websocket:
            messages = [websocket.receive_json() for _ in range(4)]

        types = [m["type"] for m in messages]
        assert types == ["audio_level", "audio_level", "audio_level", "speech_done"]
        assert messages[0]["data"]["levels"] == [0.1] * 8
        assert voice.speak_calls == [(_TEST_TEXT, "en")]

    def test_speech_done_is_sent_even_when_synthesis_fails(self) -> None:
        class _FailingVoice(FakeVoiceManager):
            async def speak_and_play(
                self, text: str, *, language: str | None = None
            ) -> AsyncIterator[list[float]]:
                raise SynthesisError("boom")
                yield []  # pragma: no cover - unreachable, makes this a generator function

        app = self._build_app(_FailingVoice())
        with TestClient(app).websocket_connect("/ws-speak-test") as websocket:
            first = websocket.receive_json()
            second = websocket.receive_json()

        assert first["type"] == "error"
        assert first["data"]["code"] == "TTS_FAILED"
        assert second["type"] == "speech_done"


class TestSpeechPacing:
    """Two settings the owner reported as "the voice is slow" (Phase 12).

    Both were measured against the real API, and both are the kind of thing
    that silently regresses when someone tidies a prompt or a config, so
    they are asserted rather than left as comments.
    """

    def test_the_model_is_told_not_to_think_before_speaking(self) -> None:
        """A native-audio CONVERSATIONAL model used as a read-aloud engine
        deliberates first — the SDK returns 'thought' parts alongside the
        audio. Reasoning about a script it was told to read verbatim buys
        nothing and cost 2.60s to first audio against 1.82s without it.
        """
        from google.genai import types

        from backend.providers.gemini_tts import _tts_config

        config = _tts_config("en")
        assert config.thinking_config == types.ThinkingConfig(thinking_budget=0)

    def test_the_instruction_does_not_ask_for_a_slow_voice(self) -> None:
        """The instruction once read "in a calm and composed voice", and the
        model obeyed by slowing down: 128 words per minute against 162 with
        the current wording, on the same sentence. Normal conversational
        speech is ~150-160 wpm. The fix was never to ask for speed, it was
        to stop asking for slowness — so this guards the absence.
        """
        from backend.providers.gemini_tts import _VERBATIM_INSTRUCTION

        lowered = _VERBATIM_INSTRUCTION.lower()
        assert "calm and composed voice" not in lowered
        assert "brisk conversational pace" in lowered
        # "composed" survives on purpose: dropping it entirely overshoots
        # into hurried.
        assert "composed" in lowered
