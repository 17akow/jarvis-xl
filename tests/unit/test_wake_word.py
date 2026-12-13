"""Wake-word detection (Phase 9).

The fast tests need no audio device and no network — the detector takes
PCM, so silence and noise are enough to prove it does NOT fire and that
debounce/reset behave. The real claim — that saying "hey jarvis" actually
fires — needs real speech, so it runs against synthesized audio and is
marked ``integration``, mirroring ``test_voice_manager.py``'s split.

These tests are also the guard on the ``onnxruntime<1.27`` pin. Under 1.27
the model scores a clear "hey jarvis" at 0.0002 instead of 0.99 — no
exception, no warning — so a version bump that silently breaks detection
fails HERE rather than in the owner's kitchen.
"""

from __future__ import annotations

import asyncio

import edge_tts
import miniaudio
import numpy as np
import pytest

from backend.managers.wake_word import (
    CHUNK_SAMPLES,
    SAMPLE_RATE,
    WakeSignal,
    WakeWordDetector,
)


def _frames(pcm: np.ndarray) -> list[np.ndarray]:
    return [pcm[i : i + CHUNK_SAMPLES] for i in range(0, len(pcm) - CHUNK_SAMPLES, CHUNK_SAMPLES)]


def _speak(text: str, voice: str = "en-US-GuyNeural") -> np.ndarray:
    """Real synthesized speech as 16 kHz mono int16, padded with silence.

    The padding is not cosmetic: the model scores a rolling window, so a
    clip fed with no lead-in never accumulates enough context and scores
    zero for reasons that have nothing to do with the phrase.
    """

    async def _synth() -> bytes:
        chunks: list[bytes] = []
        async for chunk in edge_tts.Communicate(text, voice).stream():
            if chunk["type"] == "audio":
                chunks.append(chunk["data"])
        return b"".join(chunks)

    decoded = miniaudio.decode(
        asyncio.run(_synth()),
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=SAMPLE_RATE,
    )
    pad = np.zeros(SAMPLE_RATE, dtype=np.int16)
    return np.concatenate([pad, np.array(decoded.samples, dtype=np.int16), pad])


class TestQuietInputNeverFires:
    """No device, no network — the false-positive guard."""

    def test_silence_does_not_fire(self) -> None:
        detector = WakeWordDetector()
        silence = np.zeros(SAMPLE_RATE * 3, dtype=np.int16)
        assert not any(detector.feed(f) for f in _frames(silence))

    def test_noise_does_not_fire(self) -> None:
        """An always-on mic hears room noise constantly; scoring it as a
        wake word would make the assistant interrupt unprompted."""
        rng = np.random.default_rng(1234)
        noise = (rng.standard_normal(SAMPLE_RATE * 3) * 800).astype(np.int16)
        detector = WakeWordDetector()
        assert WakeSignal.CERTAIN not in [detector.feed(f) for f in _frames(noise)]

    def test_a_score_is_exposed_for_diagnostics(self) -> None:
        detector = WakeWordDetector()
        detector.feed(np.zeros(CHUNK_SAMPLES, dtype=np.int16))
        assert 0.0 <= detector.last_score <= 1.0

    def test_reset_clears_state(self) -> None:
        detector = WakeWordDetector()
        detector.feed(np.zeros(CHUNK_SAMPLES, dtype=np.int16))
        detector.reset()
        assert detector.last_score == 0.0

    def test_status_reports_the_pinned_runtime_choices(self) -> None:
        status = WakeWordDetector().status()
        assert status["model"] == "hey_jarvis"
        # tflite has no macOS arm64 wheel; ONNX is the only option here.
        assert status["framework"] == "onnx"

    def test_the_candidate_gate_sits_below_the_acting_threshold(self) -> None:
        """Two thresholds, and the cheap one must be strictly cheaper — if
        they ever met, the second stage would never run and the bare name
        would silently stop working again."""
        status = WakeWordDetector().status()
        assert 0 < status["candidate_threshold"] < status["threshold"]


@pytest.mark.integration
class TestRealSpeechFires:
    """The actual claim, against real synthesized speech."""

    def test_hey_jarvis_fires(self) -> None:
        detector = WakeWordDetector()
        signals = [detector.feed(f) for f in _frames(_speak("Hey Jarvis"))]
        assert WakeSignal.CERTAIN in signals

    def test_jarvis_alone_is_at_least_a_candidate(self) -> None:
        """What the bare name is actually guaranteed to do.

        This test used to assert that "jarvis" alone FIRES, and it passed —
        on this one voice. A sweep over six voices x four rates says that
        was luck: two voices score the bare name like the full phrase, four
        never reach 0.5 at any rate, and the owner duly reported it not
        working (the numbers are in ``wake_word.py``). Asserting the strong
        claim again would only re-encode the bug as a passing test.

        So the honest guarantee is the weaker one: the bare name always
        clears the CANDIDATE gate, which is what hands it to the
        transcription check that can actually settle it. The wake itself is
        that check's job, and it is tested in ``test_voice_loop.py``.
        """
        detector = WakeWordDetector()
        signals = [detector.feed(f) for f in _frames(_speak("Jarvis"))]
        assert max(signals, default=WakeSignal.NONE) >= WakeSignal.CANDIDATE

    def test_the_candidate_gate_does_not_swallow_the_phrase(self) -> None:
        """Regression: adding the cheap gate broke the expensive one.

        The score ramps up through the candidate zone on its way to 0.99,
        so the first weak frame of "hey jarvis" started a debounce that
        then suppressed the strong frame a few frames later — the wake word
        simply stopped working, with no error anywhere. Two fixes hold it
        open: candidates are reported on the falling edge (so the ramp is
        never mistaken for a finished word) and their debounce is counted
        separately from a real detection's.
        """
        detector = WakeWordDetector()
        signals = [detector.feed(f) for f in _frames(_speak("Hey Jarvis"))]
        assert WakeSignal.CERTAIN in signals
        # And it fires on the strong frame, not after a detour through the
        # verifier: nothing weak is reported before it.
        assert WakeSignal.CANDIDATE not in signals[: signals.index(WakeSignal.CERTAIN)]

    def test_ordinary_speech_does_not_fire(self) -> None:
        """Never wakes on its own. It may well flag a CANDIDATE — the gate
        is meant to be crossed a couple of times a minute of solid talking
        — but a candidate is a question, not an answer, and only the
        transcription check may turn one into a wake."""
        detector = WakeWordDetector()
        speech = _speak("Good evening, the weather today is quite pleasant.")
        signals = [detector.feed(f) for f in _frames(speech)]
        assert WakeSignal.CERTAIN not in signals

    def test_uzbek_speech_does_not_false_fire(self) -> None:
        """The owner speaks Uzbek around this microphone all day. The model
        is English-trained, so unfamiliar phonetics are exactly where a
        false wake would show up."""
        detector = WakeWordDetector()
        speech = _speak("Ertaga soat o'nda uchrashuv bo'ladi.", voice="uz-UZ-SardorNeural")
        signals = [detector.feed(f) for f in _frames(speech)]
        assert WakeSignal.CERTAIN not in signals

    def test_one_utterance_fires_exactly_once(self) -> None:
        """A spoken wake word crosses the threshold in several consecutive
        frames (5 detections from ~3 utterances, measured live). Debounce is
        what stops one call from starting several conversations.
        """
        detector = WakeWordDetector()
        signals = [detector.feed(f) for f in _frames(_speak("Hey Jarvis"))]
        assert signals.count(WakeSignal.CERTAIN) == 1

    def test_the_onnxruntime_pin_still_holds(self) -> None:
        """Direct guard on the silent-failure mode. Under onnxruntime 1.27
        this same audio scores 0.0002; under the pinned range, ~0.99. A
        weak-but-nonzero score here means the pin was relaxed.
        """
        detector = WakeWordDetector()
        peak = 0.0
        for frame in _frames(_speak("Hey Jarvis")):
            detector.feed(frame)
            peak = max(peak, detector.last_score)
        assert peak > 0.9, (
            f"peak score {peak:.4f} — expected ~0.99. If this is near zero, "
            "onnxruntime>=1.27 is installed and the models fail silently; "
            "see the pin in pyproject.toml."
        )
