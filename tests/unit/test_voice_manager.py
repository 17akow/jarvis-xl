"""Voice Manager (Phase 6, multi-language in 6.1, Charon voice in 10):
silence handling, uninitialized-manager guards, error normalization, WAV
framing and language resolution need no real model and run fast/hermetic
against ``FakeTextToSpeech``. Real transcription accuracy (English,
Russian, and Uzbek's genuine limitation), real synthesis, and non-blocking
behavior run against the REAL faster-whisper model + the real Charon
engine — marked ``integration``, mirroring ``test_semantic_recall.py``'s
pattern for Phase 3B's real-model proof.
"""

from __future__ import annotations

import asyncio
import time
import wave
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.voice_fake import FakeTextToSpeech

from backend.core.interfaces import SynthesisError, TranscriptionError
from backend.managers.voice_manager import VoiceManager, _detect_language
from backend.providers.gemini_tts import GeminiCharonTTS


def _hermetic(tmp_path: Path, **tts_kwargs: object) -> tuple[VoiceManager, FakeTextToSpeech]:
    """A real VoiceManager with a fake speaking engine — real language
    resolution and real WAV framing, no network and no quota. Returns the
    engine too, so a test asserts on what the manager ASKED for rather
    than reaching into a private attribute to find out.
    """
    tts = FakeTextToSpeech(**tts_kwargs)  # type: ignore[arg-type]
    return VoiceManager(tmp_path / "models", tts), tts


class TestGuardsNeedingNoModel:
    async def test_transcribe_before_initialize_raises(self, tmp_path: Path) -> None:
        manager, _tts = _hermetic(tmp_path)
        with pytest.raises(TranscriptionError):
            await manager.transcribe(b"anything")

    async def test_empty_audio_is_silence_not_an_error(self, tmp_path: Path) -> None:
        manager, _tts = _hermetic(tmp_path)
        # No initialize() needed: the empty-bytes short-circuit runs before
        # the model is ever touched.
        result = await manager.transcribe(b"")
        assert result.text == ""
        assert result.language is None

    async def test_synthesize_empty_text_returns_empty_bytes(self, tmp_path: Path) -> None:
        manager, _tts = _hermetic(tmp_path)
        assert await manager.synthesize("") == b""
        assert await manager.synthesize("   ") == b""

    async def test_status_reports_not_loaded_before_initialize(self, tmp_path: Path) -> None:
        manager, _tts = _hermetic(tmp_path)
        status = await manager.status()
        assert status["loaded"] is False
        assert set(status["languages"]) == {"en", "ru", "uz"}


class TestSynthesisFraming:
    """Phase 10: the engine emits raw PCM and ``synthesize()`` owes its
    caller browser-playable bytes. Tested hermetically because the framing
    is this module's own job — the engine's audio content is not what is
    under test here.
    """

    async def test_synthesize_returns_a_real_wav_container(self, tmp_path: Path) -> None:
        manager, _tts = _hermetic(tmp_path)
        audio = await manager.synthesize("Good evening.")
        assert audio[:4] == b"RIFF"
        assert audio[8:12] == b"WAVE"
        with wave.open(BytesIO(audio), "rb") as wav:
            assert wav.getnchannels() == 1
            assert wav.getsampwidth() == 2
            assert wav.getframerate() == 24000
            assert wav.getnframes() > 0

    async def test_a_synthesis_failure_propagates_rather_than_falling_back(
        self, tmp_path: Path
    ) -> None:
        """The owner chose silence over a substituted voice — so the error
        must reach the caller, never be swallowed into a second engine.
        """
        manager, _tts = _hermetic(tmp_path, fail_with="quota exhausted")
        with pytest.raises(SynthesisError):
            await manager.synthesize("Good evening.")

    async def test_a_synthesis_failure_during_playback_also_propagates(
        self, tmp_path: Path
    ) -> None:
        """``speak_and_play`` feeds a background thread, so a failure has a
        queue and a thread between it and the caller — the path most likely
        to swallow one. It must still surface.
        """
        manager, _tts = _hermetic(tmp_path, fail_with="quota exhausted")
        with pytest.raises(SynthesisError):
            async for _ in manager.speak_and_play("Good evening."):
                pass


class TestLanguageResolution:
    """What the caller's language code and the text jointly decide, and
    that the ANSWER actually reaches the engine.

    Replaces Phase 6.1's audio-duration comparisons, which proved the same
    property by measuring which of three Edge-TTS voices had been picked.
    With one voice for every language (Phase 10) duration proves nothing
    about language, so the assertion moved to what is now observable and
    exact: the code handed to the engine.
    """

    async def test_a_supported_language_from_the_caller_wins(self, tmp_path: Path) -> None:
        manager, tts = _hermetic(tmp_path)
        await manager.synthesize("Assalomu alaykum, janob.", language="en")
        assert tts.calls[-1][1] == "en"

    async def test_uzbek_is_detected_when_no_language_is_given(self, tmp_path: Path) -> None:
        """The "Auto" default: the toggle starts there and sends nothing,
        so this is what the owner actually gets by default.
        """
        manager, tts = _hermetic(tmp_path)
        await manager.synthesize("Assalomu alaykum. Ertaga soat o'nda uchrashuv bo'ladi.")
        assert tts.calls[-1][1] == "uz"

    @pytest.mark.parametrize("misdetected", ["sq", "bn", "fa"])
    async def test_a_language_whisper_misdetected_is_treated_as_no_evidence(
        self, tmp_path: Path, misdetected: str
    ) -> None:
        """Under "Auto" the frontend forwards whatever Whisper detected,
        and Whisper on Uzbek speech is a documented failure — Albanian,
        Bengali and Persian are codes actually observed (see
        voice_manager.py's Multi-language note). Passing one of those
        THROUGH would tell the engine to pronounce Uzbek as Albanian, which
        is worse than telling it nothing, so the text decides instead.
        """
        manager, tts = _hermetic(tmp_path)
        await manager.synthesize(
            "Assalomu alaykum. Ertaga soat o'nda uchrashuv bo'ladi.", language=misdetected
        )
        assert tts.calls[-1][1] == "uz"

    async def test_both_speaking_paths_resolve_identically(self, tmp_path: Path) -> None:
        """``speak_and_play`` streams instead of reusing ``synthesize()``
        (Phase 10), which is exactly the kind of split where one path
        quietly stops resolving the language. Same input, same answer.
        """
        text = "Assalomu alaykum. Ertaga soat o'nda uchrashuv bo'ladi."
        # A very short clip: this genuinely opens the output device, and a
        # unit test should not play a noticeable tone on the owner's machine.
        manager, tts = _hermetic(tmp_path, seconds=0.05)
        await manager.synthesize(text)
        async for _ in manager.speak_and_play(text):
            pass
        languages = [language for _, language in tts.calls]
        assert languages == ["uz", "uz"]


class TestLanguageDetection:
    """``_detect_language`` — what ``synthesize()`` uses when the caller
    gives no language, i.e. the "Auto" default. Pure, no network.

    The bug it closes: Uzbek is Latin-script, so an unspecified language
    used to give the ENGLISH voice sounding out Uzbek — and "Auto" is what
    the toggle starts on, so that was the DEFAULT experience, not an edge
    case.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "Barcha tizimlar me'yorida ishlamoqda, janob.",
            "Assalomu alaykum Jarvis, ishlar qalay?",
            "Ertaga soat o'nda uchrashuv bo'ladi.",
            "Bugungi rejalarim haqida qisqacha eslatma ber.",
            "Hujjat tayyor.",
            "Ha.",
            "Yo'q.",
            "Rahmat.",
        ],
    )
    def test_uzbek_is_detected(self, text: str) -> None:
        assert _detect_language(text) == "uz"

    @pytest.mark.parametrize(
        "text",
        [
            "All systems are operating normally, sir.",
            "Should I delete the config file? Say yes or no.",
            "Testing the real voice pipeline.",
            "Yes.",
            "Always, sir.",
            "Nothing needs your attention.",
        ],
    )
    def test_english_is_detected(self, text: str) -> None:
        assert _detect_language(text) == "en"

    @pytest.mark.parametrize(
        "text",
        ["Привет, сэр. Все системы работают штатно.", "Да.", "Подтверждаю."],
    )
    def test_russian_is_detected_by_script(self, text: str) -> None:
        assert _detect_language(text) == "ru"

    def test_the_assistants_own_name_does_not_read_as_english(self) -> None:
        """Regression guard, found by measurement rather than foreseen:
        "J.A.R.V.I.S" tokenizes to single letters, two of which ("a", "i")
        are English words. That made the assistant's own Uzbek
        self-introduction — the single most likely first sentence the owner
        ever hears — come out in the English voice. Single-letter words are
        excluded from the marker set precisely for this.
        """
        text = "Men J.A.R.V.I.S.man, sizning shaxsiy sun'iy intellekt yordamchingiz."
        assert _detect_language(text) == "uz"

    @pytest.mark.parametrize(
        "text",
        [
            "Scanning the logs for errors now.",  # "scan-ning" looks like the Uzbek -ning
            "The scan is running.",  # "run-ning"
            "That number is similar to the dollar amount.",  # -lar
            "The queue is quiet and the request was quick.",  # q without u
        ],
    )
    def test_english_that_superficially_looks_uzbek_is_still_english(self, text: str) -> None:
        """These are the measured false positives that ruled out the
        obvious "detect Uzbek by suffix" approach — ``-ning`` matches
        English gerunds and ``-lar`` matches "similar"/"dollar". Detecting
        English positively sidesteps all of them; these keep it that way.
        """
        assert _detect_language(text) == "en"


@pytest.mark.integration
class TestRealSpeechRoundTrip:
    """The core Task 0 feasibility claim, re-proven as an actual test (not
    just the ad-hoc script run during Task 0): real audio in, real accurate
    text out, in well under a second on CPU.
    """

    @pytest.fixture
    async def voice(self, tmp_path: Path) -> AsyncIterator[VoiceManager]:
        """The REAL pair: faster-whisper plus the real Charon engine. Needs
        the Gemini key in the OS keychain, like every other integration
        test that reaches a provider.
        """
        charon = GeminiCharonTTS()
        await charon.initialize()
        manager = VoiceManager(tmp_path / "models", charon)
        await manager.initialize()
        try:
            yield manager
        finally:
            await manager.shutdown()

    async def test_a_synthesized_sentence_transcribes_back_accurately(
        self, voice: VoiceManager
    ) -> None:
        audio = await voice.synthesize("Should I delete the config file? Say yes or no.")
        assert len(audio) > 0

        t0 = time.monotonic()
        result = await voice.transcribe(audio)
        elapsed = time.monotonic() - t0

        assert "delete" in result.text.lower()
        assert "config" in result.text.lower()
        assert result.language == "en"
        assert elapsed < 5.0, "push-to-talk STT must stay well under a few seconds on CPU"

    async def test_genuinely_silent_audio_transcribes_to_nothing(self, voice: VoiceManager) -> None:
        # A short block of digital silence (16-bit PCM zeros, WAV container)
        # -- VAD filtering must report no speech rather than hallucinate text.
        import io
        import wave

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x00\x00" * 16000)  # 1s of silence
        result = await voice.transcribe(buf.getvalue())
        assert result.text == ""
        assert result.language is None

    async def test_undecodable_bytes_raise_a_normalized_error_not_a_crash(
        self, voice: VoiceManager
    ) -> None:
        with pytest.raises(TranscriptionError):
            await voice.transcribe(b"this is not audio, just plain garbage bytes 1234567890")

    async def test_synthesis_produces_a_real_playable_clip(self, voice: VoiceManager) -> None:
        """The container is asserted hermetically in ``TestSynthesisFraming``;
        what this adds is that the real engine put real AUDIO inside it —
        a valid empty WAV would satisfy the framing test alone.
        """
        audio = await voice.synthesize("Testing one two three.")
        assert audio[:4] == b"RIFF"
        with wave.open(BytesIO(audio), "rb") as wav:
            seconds = wav.getnframes() / wav.getframerate()
        assert 0.5 < seconds < 10.0, "a short sentence must produce a plausibly short clip"

    async def test_health_reports_the_real_engine_state(self, voice: VoiceManager) -> None:
        """Since Phase 10 this no longer SYNTHESIZES to prove TTS works (see
        ``health``'s docstring — the HUD polls this every few seconds and
        every synthesis costs rate-limited quota). It still reports real
        state: both halves are genuinely initialized here.
        """
        health = await voice.health()
        assert health["status"] == "healthy"
        assert health["stt"]["status"] == "healthy"
        assert health["tts"]["status"] == "healthy"
        assert health["tts"]["voice"] == "Charon"

    async def test_synthesis_does_not_block_the_event_loop(self, voice: VoiceManager) -> None:
        """The speaking engine is natively async I/O (see voice_manager.py's module
        docstring for why no executor wrapping is used) -- proven here by a
        concurrent ticking task that must keep making progress WHILE a
        synthesis call is in flight, not just before/after it.
        """
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(50):
                await asyncio.sleep(0.01)
                ticks += 1

        ticker_task = asyncio.create_task(ticker())
        await voice.synthesize("This is a somewhat longer sentence to give synthesis real time.")
        ticker_task.cancel()

        assert ticks > 5, (
            "the ticker should have advanced many times DURING synthesis if the "
            "event loop was never blocked; a low count means synthesis blocked it"
        )

    async def test_transcription_runs_off_the_event_loop_via_to_thread(
        self, voice: VoiceManager
    ) -> None:
        """STT is CPU-bound and synchronous (unlike TTS) -- this proves the
        ``asyncio.to_thread`` wrapping actually keeps the loop free during a
        real transcription, the same property as the TTS test above.
        """
        audio = await voice.synthesize(
            "A somewhat longer sentence so transcription takes measurable time to complete."
        )
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(50):
                await asyncio.sleep(0.01)
                ticks += 1

        ticker_task = asyncio.create_task(ticker())
        await voice.transcribe(audio)
        ticker_task.cancel()

        assert ticks > 3, "the event loop must stay responsive during a real transcription"


@pytest.mark.integration
class TestMultiLanguage:
    """Phase 6.1's core claim, re-verified as an actual test (not just the
    ad-hoc investigation): English and Russian auto-detect and transcribe
    accurately with zero caller effort; Uzbek auto-detection is genuinely
    unreliable (a real Whisper limitation, not a bug here) but becomes
    usable for SHORT commands once the language is forced — which is
    exactly what makes Uzbek voice approval viable. See
    ``backend/managers/voice_manager.py``'s module docstring for the full
    investigation this documents.
    """

    @pytest.fixture
    async def voice(self, tmp_path: Path) -> AsyncIterator[VoiceManager]:
        """The REAL pair: faster-whisper plus the real Charon engine. Needs
        the Gemini key in the OS keychain, like every other integration
        test that reaches a provider.
        """
        charon = GeminiCharonTTS()
        await charon.initialize()
        manager = VoiceManager(tmp_path / "models", charon)
        await manager.initialize()
        try:
            yield manager
        finally:
            await manager.shutdown()

    async def test_russian_auto_detects_and_transcribes_accurately(
        self, voice: VoiceManager
    ) -> None:
        audio = await voice.synthesize("Завтра в десять часов состоится встреча.", language="ru")
        result = await voice.transcribe(audio)  # no language forced -- auto-detect
        assert result.language == "ru"
        assert "встреча" in result.text.lower()

    async def test_a_short_russian_yes_no_auto_detects_correctly(self, voice: VoiceManager) -> None:
        for word, expect_language in (("Да.", "ru"), ("Нет.", "ru")):
            audio = await voice.synthesize(word, language="ru")
            result = await voice.transcribe(audio)
            assert result.language == expect_language
            assert word.rstrip(".").lower() in result.text.lower()

    async def test_uzbek_auto_detect_is_unreliable_a_documented_limitation(
        self, voice: VoiceManager
    ) -> None:
        """This is NOT a test we want to keep failing forever — it exists to
        make the known Whisper/Uzbek gap an explicit, visible regression
        guard (a future model upgrade that fixes this should make this
        assertion fail loudly, prompting a deliberate update, not a silent
        behavior change nobody notices).
        """
        audio = await voice.synthesize("Ertaga soat o'nda uchrashuv bo'ladi.", language="uz")
        result = await voice.transcribe(audio)  # auto-detect, deliberately
        assert result.language != "uz", (
            "if this now passes, faster-whisper's Uzbek auto-detection may have "
            "improved -- update the module docstring's investigation and consider "
            "dropping the forced-language requirement for Uzbek"
        )

    async def test_uzbek_short_words_are_usable_once_the_language_is_forced(
        self, voice: VoiceManager
    ) -> None:
        audio = await voice.synthesize("Ha.", language="uz")
        result = await voice.transcribe(audio, language="uz")
        assert result.language == "uz"
        assert result.text.strip().lower().rstrip("!.") == "ha"

    async def test_a_named_language_really_changes_the_pronunciation(
        self, voice: VoiceManager
    ) -> None:
        """That a NAMED language actually changes how the text is spoken:
        synthesizing then transcribing Russian round-trips correctly, which
        would not happen reliably if the engine had read Cyrillic with
        English pronunciation.

        The three tests that used to follow this one compared decoded audio
        DURATIONS to prove which of three Edge-TTS voices had been selected.
        Phase 10 left one voice for all three languages, so duration says
        nothing about language any more — that property moved to
        ``TestLanguageResolution``, which asserts the resolved code exactly
        and hermetically instead of inferring it from six network calls.
        """
        audio = await voice.synthesize("Подтверждаю.", language="ru")
        result = await voice.transcribe(audio, language="ru")
        assert "подтвержда" in result.text.lower()


class TestCloudEarRouting:
    """Which engine hears which language (Phase 11).

    Uzbek is the only language routed to the cloud, and that is not a
    preference — it is the one language faster-whisper provably cannot do
    (see this module's Multi-language note). English and Russian stay local
    because they are already accurate there and cost nothing, while every
    cloud call spends a rate-limited quota this project has exhausted in
    ordinary use more than once.
    """

    class _Ear:
        def __init__(self, *, available: bool = True, transcript: str = "salom janob") -> None:
            self.is_available = available
            self._transcript = transcript
            self.calls: list[tuple[str, str | None]] = []

        async def transcribe(
            self, audio: bytes, *, mime_type: str, language: str | None = None
        ) -> str:
            self.calls.append((mime_type, language))
            return self._transcript

    def _manager(self, tmp_path: Path, ear: object | None) -> VoiceManager:
        class _Silent:
            voice = "none"
            sample_rate = 24000

            async def stream(self, text: str, *, language: str | None = None) -> Any:
                return
                yield  # pragma: no cover

        return VoiceManager(tmp_path / "models", _Silent(), ear)  # type: ignore[arg-type]

    async def test_uzbek_goes_to_the_cloud_ear(self, tmp_path: Path) -> None:
        ear = self._Ear()
        manager = self._manager(tmp_path, ear)
        # No local model loaded — reaching Whisper at all would raise.
        result = await manager.transcribe(b"RIFF....", language="uz")
        assert result.text == "salom janob"
        assert result.language == "uz"
        assert ear.calls == [("audio/wav", "uz")]

    @pytest.mark.parametrize("language", ["en", "ru", None])
    async def test_other_languages_stay_local(self, tmp_path: Path, language: str | None) -> None:
        ear = self._Ear()
        manager = self._manager(tmp_path, ear)
        with pytest.raises(TranscriptionError):
            # Proves it went local: the local path is the only one that
            # needs initialize(), so an uninitialized manager raises there.
            await manager.transcribe(b"RIFF....", language=language)
        assert ear.calls == []

    async def test_an_unavailable_ear_falls_back_to_local(self, tmp_path: Path) -> None:
        """A poor Uzbek transcript beats an assistant that refuses to
        listen: the owner hears a wrong answer they can correct."""
        ear = self._Ear(available=False)
        manager = self._manager(tmp_path, ear)
        with pytest.raises(TranscriptionError):
            await manager.transcribe(b"RIFF....", language="uz")
        assert ear.calls == []

    async def test_no_ear_configured_falls_back_to_local(self, tmp_path: Path) -> None:
        manager = self._manager(tmp_path, None)
        with pytest.raises(TranscriptionError):
            await manager.transcribe(b"RIFF....", language="uz")

    async def test_silence_from_the_cloud_ear_reports_no_language(self, tmp_path: Path) -> None:
        """Matching the local path's contract exactly, so callers cannot
        tell which engine answered."""
        ear = self._Ear(transcript="")
        manager = self._manager(tmp_path, ear)
        result = await manager.transcribe(b"RIFF....", language="uz")
        assert result.text == ""
        assert result.language is None
