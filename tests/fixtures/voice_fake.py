"""In-memory fake IVoice — no model load, no network, ever.

Used to keep hermetic integration tests (chat/agent/tool WS tests that
don't exercise voice at all) fast: ``backend.bootstrap.create_app``
constructs a REAL ``VoiceManager`` by default, and its ``initialize()``
loads the real faster-whisper model (~1-17s) — paid unconditionally by
every ``with TestClient(app)`` boot unless a fake is injected here, the
same injection pattern already used for ``providers``/``tool_manager``/
``vector_store``.

Excluded from mypy --strict (see pyproject.toml `[tool.mypy] exclude`)
like the rest of tests/fixtures/.
"""

from __future__ import annotations

import math
import struct
from collections.abc import AsyncIterator
from typing import Any

from backend.core.interfaces import (
    IManager,
    ITextToSpeech,
    IVoice,
    SynthesisError,
    TranscriptionResult,
)

#: Phase 10: the speaking engine is a keyed cloud API, so a REAL
#: ``VoiceManager`` can no longer be constructed in a unit test without one
#: of these. Kept here beside ``FakeVoiceManager`` because it serves the
#: same purpose at a different layer: that fake replaces the whole manager
#: for tests that don't exercise voice; this one lets a test exercise the
#: real manager's own logic (language resolution, WAV framing, chunked
#: playback) with no network and no quota.
_FAKE_SAMPLE_RATE = 24000


class FakeTextToSpeech(ITextToSpeech):
    """Deterministic, instant, offline. Emits a real 300Hz tone rather than
    silence so a caller's band-level maths has genuine energy to measure —
    silence would let a broken FFT pass by returning zeros that look
    correct. Yields several chunks so streaming consumers are exercised on
    more than one iteration.
    """

    def __init__(
        self,
        *,
        seconds: float = 0.6,
        chunks: int = 3,
        available: bool = True,
        fail_with: str | None = None,
    ) -> None:
        self.seconds = seconds
        self.chunks = chunks
        self._available = available
        self._fail_with = fail_with
        self.calls: list[tuple[str, str | None]] = []

    @property
    def voice(self) -> str:
        return "FakeVoice"

    @property
    def sample_rate(self) -> int:
        return _FAKE_SAMPLE_RATE

    @property
    def is_available(self) -> bool:
        return self._available

    async def stream(self, text: str, *, language: str | None = None) -> AsyncIterator[bytes]:
        self.calls.append((text, language))
        if self._fail_with is not None:
            raise SynthesisError(self._fail_with)
        if not text.strip():
            return
        total = int(_FAKE_SAMPLE_RATE * self.seconds)
        per_chunk = max(1, total // self.chunks)
        for start in range(0, total, per_chunk):
            frames = [
                int(8000 * math.sin(2 * math.pi * 300 * (start + i) / _FAKE_SAMPLE_RATE))
                for i in range(min(per_chunk, total - start))
            ]
            yield struct.pack(f"<{len(frames)}h", *frames)


#: Phase 7.1's default fake band levels — two deterministic, real-shaped
#: (8 values, 0.0-1.0) readings, enough for a test to assert an
#: audio_level message actually carries data without touching real audio
#: hardware or the network.
_DEFAULT_FAKE_LEVELS: list[list[float]] = [[0.5] * 8, [0.3] * 8]


class FakeVoiceManager(IVoice, IManager):
    """Deterministic, instant. ``transcribe`` returns a fixed/injectable
    transcript + language; ``synthesize`` returns a small fixed byte
    string (never real audio) so tests can assert on it without decoding
    anything, and records the language it was asked to speak in.
    ``speak_and_play`` (Phase 7.1) likewise never touches sounddevice —
    it yields fixed/injectable levels and records what it was asked to
    speak.
    """

    def __init__(
        self,
        *,
        transcript: str = "fake transcript",
        language: str = "en",
        speak_levels: list[list[float]] | None = None,
    ) -> None:
        self.transcript = transcript
        self.language = language
        self.synthesize_calls: list[tuple[str, str | None]] = []
        self.transcribe_calls: list[tuple[bytes, str | None]] = []
        self.speak_calls: list[tuple[str, str | None]] = []
        self.stop_calls = 0
        self.stopped = False
        self._speak_levels = speak_levels if speak_levels is not None else _DEFAULT_FAKE_LEVELS

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def health(self) -> dict[str, Any]:
        return {"status": "healthy", "stt": {"status": "healthy"}, "tts": {"status": "healthy"}}

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        return {"loaded": True}

    async def transcribe(
        self, audio_bytes: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> TranscriptionResult:
        self.transcribe_calls.append((audio_bytes, language))
        if not audio_bytes:
            return TranscriptionResult(text="", language=None)
        return TranscriptionResult(text=self.transcript, language=language or self.language)

    async def synthesize(self, text: str, *, language: str | None = None) -> bytes:
        self.synthesize_calls.append((text, language))
        if not text.strip():
            return b""
        return b"FAKE_WAV_AUDIO:" + text.encode("utf-8")

    async def speak_and_play(
        self, text: str, *, language: str | None = None
    ) -> AsyncIterator[list[float]]:
        self.speak_calls.append((text, language))
        if not text.strip():
            return
        self.stopped = False
        for levels in self._speak_levels:
            # Mirrors the real manager: an interrupted utterance ends early
            # and WITHOUT error, so callers cannot tell the two apart by
            # exception handling alone.
            if self.stopped:
                return
            yield levels

    def stop_speaking(self) -> None:
        self.stop_calls += 1
        self.stopped = True
