"""Voice Manager (Phase 6) — the sole STT/TTS touch point.

**Voice is a transport, not a new pipeline** (see the ``IVoice`` module
note in ``backend/core/interfaces.py``). This manager knows nothing about
chat, sessions, or approvals — it does exactly two things: turn audio into
text, and turn text into audio. Everything downstream of a transcript (the
agent, the tools, the approval flow) is the SAME code a typed message
already goes through, so voice grants no new authority.

**Technology.** STT is faster-whisper (Task 0 decision, owner-confirmed —
matching docs/ARCHITECTURE.md §31 / TECH_STACK.md §10 / README.md, not the
phase brief's proposed Groq Whisper): fully local, no API key. Functionally
verified before adding (Phase 3B's discipline): a real ~9-word clip
transcribed in 0.6s on CPU with the smallest model, 100% accurate.

TTS is **Charon, via ``backend/providers/gemini_tts.py`` (Phase 10)** — it
replaced Edge-TTS's ``en-US-GuyNeural`` because the owner picked the voice
by ear from the Live API's own output, and the assistant had until then
sounded like one person in a live voice session and someone else in every
other reply. That provider owns the SDK and the key; this manager receives
an ``ITextToSpeech`` and never learns a credential exists. The measured
cost of the change (~2.4s to first audio against Edge-TTS's ~1.4s to
complete audio) and the reasons for the engine choice are documented at
that provider, next to the numbers.

**No fallback, by the owner's decision.** If Gemini is unreachable or out
of quota the assistant stays silent and the reply remains on screen as
text. Substituting a different voice on failure is exactly what "always
this voice" rules out, so ``SynthesisError`` propagates rather than
degrading to a second engine.

**Multi-language (Phase 6.1).** The model is the MULTILINGUAL variant
(``tiny``, not ``tiny.en``) — required for Uzbek/Russian at all; English
accuracy is unaffected (re-verified live after the switch). Language
handling is asymmetric on purpose, because live testing (not assumption)
showed the two directions behave very differently:
  - English and Russian: auto-detect confidently and accurately at every
    model size tried (tiny through medium) — the default path, no caller
    action needed.
  - Uzbek: a genuine, verified Whisper limitation, not a config issue.
    Auto-detect misidentifies the language entirely (seen: Albanian,
    Bengali, Persian, Chinese, Japanese, confidence as low as 0.25-0.53)
    and even FORCING ``language="uz"`` only gets phonetically-approximate
    text, not real Uzbek orthography, at every size up to ``medium``
    (whose 251s cold load also rules it out here). Short common words
    ("Ha." / "Yo'q.") transcribe usably once forced, which is what makes
    Uzbek voice APPROVAL viable even though free-form dictation stays
    rough. See ``IVoice``'s module docstring in ``backend/core/
    interfaces.py`` for the full investigation.

Consequently: ``transcribe()``'s ``language`` parameter is a FORCE, not a
hint — omit it for EN/RU auto-detect; the caller (frontend) supplies it
explicitly (an owner-set per-session preference) for Uzbek. This manager
holds no session/preference state itself — see the module-level note.

**TTS picks its own language when the caller doesn't (Phase 6.2).** The
asymmetry above is about STT. For TTS the failure was quieter and worse:
Uzbek is Latin-script, so an unspecified language silently produced
ENGLISH pronunciation sounding out Uzbek orthography — intelligible enough
to pass casual testing, and the DEFAULT experience, since the language
toggle starts on "Auto" and sends no language at all. Both speaking paths
resolve the language through ``_resolve_language()`` (see
``_detect_language``'s docstring for why it identifies English positively
and defaults to Uzbek, and for the measured false positives that ruled out
the obvious "look for Uzbek" approach) rather than falling back to
English. An explicit language from the caller still wins outright —
detection only fills the gap. Since Phase 10 the result NAMES the language
to one voice rather than selecting between three.

**Isolation.** This is the ONLY module that imports ``faster_whisper`` —
enforced structurally by ``tests/unit/test_voice_boundary.py``, the same
pattern as ``backend/managers/vector_store.py`` (the sole
qdrant_client/fastembed importer). Nothing above this manager touches it.

**No credential surface, verified by construction.** STT needs no API key,
and the TTS engine that does need one is injected rather than constructed
here — so there is still nothing in this module to leak: the strongest
possible form of the "secret never reaches a log line" guarantee this
project has applied to every other key. Confirmed structurally (this
module touches neither ``backend.security.secrets`` nor ``keyring``); the
key lives in ``backend/providers/gemini_tts.py``, alongside the Live
session's in ``gemini_live.py``. Phase 10 moved the credential, it did not
weaken the boundary.

**Blocking behavior, by mechanism, not by rote wrapping.** STT
(``WhisperModel.transcribe``) is synchronous and CPU-bound — it runs via
``asyncio.to_thread`` so a transcription never stalls the event loop for
other concurrent WS sessions. TTS is natively async I/O (a streamed
WebSocket call, no local encoding) — already non-blocking by construction,
so wrapping it in an executor as well would be redundant, not more
correct. Model loading is also CPU/disk-bound (cold: ~17s downloading;
warm: ~1s from cache) and likewise runs off the event loop.

**Direct system audio output (Phase 7.1).** ``speak_and_play()`` moves TTS
*playback* from the frontend's ``<audio>`` element to the backend process
itself, via ``sounddevice`` (PortAudio) — the owner's decision after
comparing against Mark-L-main's TTS module (see that phase's design
report); live-verified beforehand that PortAudio's resolved default output
device matches the OS's actual default device, not assumed. Phase 10
removed the decode step this used to need: the engine emits raw PCM
already, so ``miniaudio`` (which decoded Edge-TTS's MP3) is no longer
imported here at all — one dependency fewer between the model and the
speaker, not a workaround.

Playback itself runs in a background thread (``asyncio.to_thread``), never
directly on the event loop: ``sounddevice.OutputStream.write()`` blocks
until its internal buffer has room, which is exactly the blocking
behavior Mark-L-main's simpler ``sd.play()``/``sd.wait()`` has too — fine
for a single-threaded desktop app, but this backend serves potentially
concurrent WS sessions, so it must never run inline on the event loop.
Per-chunk band levels are computed in that same thread and handed back to
the event loop via ``loop.call_soon_threadsafe`` into an ``asyncio.Queue``,
which ``speak_and_play`` drains as an async generator — the same
"streamed while still doing real work off the event loop" shape
``transcribe()``/``initialize()`` already use, just with output instead of
input.

**Real amplitude, not a spectrum — and why that's the honest tradeoff.**
The frontend's old client-side ``AnalyserNode`` gave a fine-grained
frequency spectrum (dozens of bins) at 60fps for free from the browser
itself. A backend-computed level can't match that resolution without
real added complexity, so ``_band_levels()`` computes 8 bands via a plain
FFT per ~100ms chunk of the ACTUAL audio about to play — genuinely real
per-band energy, just coarser than before, never fabricated. The band
edges are capped to 80Hz-8kHz (speech's actual energy range) rather than
stretching to full Nyquist (~22kHz) — live-measured first with the full
range: the top band came out essentially dead (max magnitude 0.07 vs.
~50 in the lower bands, human speech has virtually no energy up there),
so all 8 bands would not have been meaningfully informative. Re-measured
with the 8kHz cap: every band carries real, comparable-scale energy.
``_REFERENCE_MAGNITUDE`` (35.0) is likewise not a guess — it's picked
from live-measuring a real ~20-word English synthesis's band magnitudes
(95th percentile ~22, 99th ~32, max ~47) so normal speech maps to a
readable ~0.3-0.9 visual range with occasional peaks clipping at 1.0,
rather than either flattening everything to "maxed out" (per-chunk
self-normalization would do exactly that — and would itself be a form of
fabricated amplitude, the thing Phase 7's invariant forbids) or leaving
the visualization looking anemic.

**Not wired into ``health()``, on purpose.** The HUD polls ``/health``
every few seconds; making that call audibly speak through the speakers on
every poll would be a genuinely disruptive side effect for a status check.
Since Phase 10 ``health()`` no longer synthesizes at all — see its own
docstring for why proving the voice works by spending its rate-limited
quota is a worse check than not proving it.

**Known limitation, not engineered around:** two sessions calling
``speak_and_play`` at the same moment would each open their own
``OutputStream`` and could audibly overlap. This app is a single-owner
desktop assistant where that's an unlikely edge case, not a data-safety
concern (PortAudio/CoreAudio mixes concurrent streams to the same device
without erroring) — not worth a mutex today.
"""

from __future__ import annotations

import asyncio
import io
import logging
import queue
import re
import threading
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel

from backend.core.interfaces import (
    IManager,
    ISpeechToText,
    ITextToSpeech,
    IVoice,
    TranscriptionError,
    TranscriptionResult,
)

logger = logging.getLogger(__name__)

# The smallest MULTILINGUAL model: fast enough for push-to-talk on CPU
# (live-verified: ~0.6s for a 9-word English clip, ~0.2-0.7s for Russian)
# and — critically — the ".en"-suffixed variant used before Phase 6.1 has
# NO multilingual capability at all. Re-verified live that switching to the
# multilingual model does not regress English accuracy. A larger model was
# tried (up to "medium") specifically to see if it helped Uzbek; it didn't
# (see the module docstring), so there is no accuracy reason to pay for one
# here.
_MODEL_NAME = "tiny"

# The languages this assistant supports. Since Phase 10 this is no longer a
# voice LOOKUP — Charon speaks all three, so there is one voice and the
# language only tells it how to pronounce (see ``gemini_tts.py``). What the
# set is still for is deciding whether a caller-supplied code carries usable
# information at all; see ``synthesize`` for why an unsupported code is
# treated as no evidence rather than as a wrong answer.
_SUPPORTED_LANGUAGES = frozenset({"en", "ru", "uz"})

#: The one language routed to the cloud ear. Not a list, because it is not
#: a preference: English and Russian are already accurate locally and free,
#: and Uzbek is the single language the local model provably cannot do (see
#: this module's Multi-language note and backend/providers/gemini_stt.py).
_CLOUD_STT_LANGUAGE = "uz"

#: The voice loop hands over WAV — the container the cloud engine is told
#: it is receiving. Kept next to the routing so the two cannot drift.
_CAPTURE_MIME_TYPE = "audio/wav"

# VAD filtering treats genuine silence as "no segments" rather than
# hallucinating text from noise — this is what makes ``transcribe()``
# return "" for silence without any bespoke silence-detection code.
_VAD_FILTER = True

# Phase 7.1 (direct system audio output) — see the module docstring's
# "Real amplitude, not a spectrum" section for how each of these four
# constants was actually measured, not guessed.
_N_BANDS = 8
_CHUNK_MS = 100
_BAND_HI_CAP_HZ = 8000.0
_REFERENCE_MAGNITUDE = 35.0


# English's closed-class words: a small, fixed, high-frequency set that
# appears in essentially every real English sentence and never in Uzbek.
# Single-letter words are deliberately EXCLUDED — "a" and "i" would match
# the letters of a dotted acronym, and "J.A.R.V.I.S" appears in the
# assistant's own self-introduction, which is exactly the sentence that
# must not be misread (found by measurement, not foreseen).
_ENGLISH_MARKERS = frozenset({
    "the", "is", "are", "was", "were", "be", "been", "am", "an", "and",
    "or", "but", "if", "of", "to", "in", "on", "at", "for", "with", "from",
    "that", "this", "these", "those", "it", "its", "you", "your", "my",
    "we", "our", "they", "their", "he", "she", "his", "her", "not", "no",
    "yes", "ok", "okay", "sir", "have", "has", "had", "do", "does", "did",
    "will", "would", "can", "could", "should", "may", "might", "must",
    "there", "here", "what", "when", "where", "which", "who", "how", "why",
    "all", "any", "some", "now", "then", "than", "as", "by", "about",
})  # fmt: skip

_CYRILLIC = re.compile(r"[Ѐ-ӿ]")
_LATIN_WORD = re.compile(r"[a-z']+")


def _detect_language(text: str) -> str:
    """Which of the three supported languages ``text`` is written in, used
    ONLY when the caller supplied no explicit language.

    **Why this exists.** Uzbek is written in Latin script, so nothing about
    the text itself flags it as Uzbek — an unspecified language silently
    produced ENGLISH pronunciation sounding out Uzbek orthography. The
    language toggle fixed that when the owner set it explicitly, but its
    default is "Auto", which sends no language at all, so the default
    experience was still wrong.

    **Still needed after Phase 10.** The single Charon voice removed the
    voice-SELECTION reason for this function, but not the pronunciation
    one: a model handed Latin-script Uzbek with no language named can still
    read it as misspelled English. What this resolves is now passed to the
    engine as a stated language rather than used to look a voice up.

    **Why it detects English rather than Uzbek.** The obvious approach —
    look for Uzbek — fails: Uzbek is agglutinative and open-class, so any
    word list or suffix rule is incomplete, and the suffixes that look
    distinctive collide badly with English (``-ning`` matches "scanning"
    and "running"; ``-lar`` matches "similar" and "dollar" — both measured,
    not theorised). English's function words are the opposite: a small
    closed set that is present in almost every English sentence and absent
    from Uzbek. So English is identified POSITIVELY and Uzbek is the
    default, which also matches whose assistant this is.

    Consequence worth stating plainly: an unrecognised language (French,
    say) is spoken by the Uzbek voice rather than the English one. With
    exactly three supported languages that is not a regression — it is the
    same "unsupported input gets the default" behaviour as before, with a
    default that fits the owner.
    """
    if _CYRILLIC.search(text):
        return "ru"
    words = {w for w in _LATIN_WORD.findall(text.lower()) if len(w) > 1}
    if words & _ENGLISH_MARKERS:
        return "en"
    return "uz"


def _pcm_to_float32(pcm: bytes) -> np.ndarray:
    """Raw mono int16 PCM -> float32 in -1.0..1.0. A pure function, so the
    playback maths stays testable with no audio hardware.

    Dividing by 32768 puts the samples on exactly the scale the previous
    engine's decoder produced, which is what lets ``_REFERENCE_MAGNITUDE``
    (measured against that scale) stay valid across the Phase 10 engine
    change rather than needing a silent re-calibration.

    An odd trailing byte cannot form an int16 sample, so it is dropped —
    a truncated chunk is a transport artifact, not something to raise over.
    """
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return np.empty(0, dtype=np.float32)
    return np.frombuffer(pcm, dtype=np.int16, count=usable // 2).astype(np.float32) / 32768.0


def _to_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap raw mono int16 PCM in a WAV container.

    ``synthesize()``'s contract is browser-playable bytes, and the engine
    emits headerless PCM. A 44-byte RIFF header satisfies that with the
    standard library alone — the alternative, re-encoding to MP3, would add
    an encoder dependency to compress audio that is played once locally.
    """
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


def _band_levels(chunk: np.ndarray, sample_rate: int) -> list[float]:
    """8 real per-band energy levels (0.0-1.0) for one chunk of the ACTUAL
    audio about to play — see the module docstring for why the band edges
    are capped at 8kHz and why ``_REFERENCE_MAGNITUDE`` is a fixed
    constant rather than a per-chunk peak (per-chunk normalization would
    flatten quiet and loud passages to the same "maxed out" visual, which
    is itself a form of fabricated amplitude).
    """
    if chunk.size < 8:
        return [0.0] * _N_BANDS
    windowed = chunk * np.hanning(len(chunk))
    spectrum = np.abs(np.fft.rfft(windowed))
    freqs = np.fft.rfftfreq(len(chunk), d=1.0 / sample_rate)
    hi = min(_BAND_HI_CAP_HZ, float(freqs[-1]))
    edges = np.geomspace(max(80.0, float(freqs[1])), hi, _N_BANDS + 1)
    levels: list[float] = []
    for lo, high in zip(edges[:-1], edges[1:], strict=True):
        mask = (freqs >= lo) & (freqs < high)
        magnitude = float(np.mean(spectrum[mask])) if mask.any() else 0.0
        levels.append(min(1.0, magnitude / _REFERENCE_MAGNITUDE))
    return levels


def _play_stream_and_report(
    pcm_queue: queue.Queue[bytes | None],
    sample_rate: int,
    loop: asyncio.AbstractEventLoop,
    levels_queue: asyncio.Queue[list[float] | None],
    stop: threading.Event,
) -> None:
    """Runs entirely in a background thread (never the event loop): plays
    PCM to the system's default output device (live-verified to resolve to
    the OS's actual default device, not assumed) as it ARRIVES on
    ``pcm_queue``, reporting each chunk's real band levels back to the
    event loop.

    **``stop`` is the only way to cut a reply short, and it has to be a
    flag rather than a cancellation.** This body runs under
    ``asyncio.to_thread``, which cannot be cancelled — cancelling the task
    that awaits it just leaves the thread writing audio to the speakers
    with nobody listening for it to finish. So interruption is cooperative:
    checked between chunks, which bounds how long a barged-in reply keeps
    talking to one ``_CHUNK_MS`` window.

    **Why it consumes a queue rather than a finished array (Phase 10).**
    The engine takes ~4-5s to finish a sentence but emits its first audio
    at ~2.0-2.5s. Waiting for the whole thing before opening the output
    stream would make the owner wait the full time on every reply, so the
    producer feeds this thread and playback begins on the first chunk. A
    plain ``queue.Queue`` (not an asyncio one) because the blocking ``get``
    belongs on this side of the thread boundary — the producer hands
    chunks over from the event loop with ``put``, which never blocks.

    Chunks arrive at whatever size the engine emits, so they are
    re-assembled into fixed ``_CHUNK_MS`` windows before playing: the band
    levels are calibrated per window (see ``_REFERENCE_MAGNITUDE``), and
    engine-sized chunks would make the visualization's update rate an
    artifact of the transport.

    Always ends with a ``None`` sentinel — even on failure — so the
    consuming async generator can never hang waiting for a chunk that will
    never come.
    """
    chunk_samples = max(1, int(sample_rate * _CHUNK_MS / 1000))
    pending = np.empty(0, dtype=np.float32)

    def emit(chunk: np.ndarray, stream: sd.OutputStream) -> None:
        stream.write(chunk)
        loop.call_soon_threadsafe(levels_queue.put_nowait, _band_levels(chunk, sample_rate))

    try:
        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as stream:
            while not stop.is_set():
                item = pcm_queue.get()
                if item is None:
                    break
                pending = np.concatenate((pending, _pcm_to_float32(item)))
                while pending.size >= chunk_samples and not stop.is_set():
                    emit(pending[:chunk_samples], stream)
                    pending = pending[chunk_samples:]
            # The tail is shorter than a full window; playing it is what
            # makes the last syllable audible rather than clipped. Skipped
            # when interrupted — the owner asked for silence, and a final
            # fragment of the sentence they cut off is not silence.
            if pending.size and not stop.is_set():
                emit(pending, stream)
    except Exception:  # noqa: BLE001 - playback failure ends the stream, never crashes the app
        logger.exception("tts playback failed", extra={"event": "TtsPlaybackFailed"})
    finally:
        # Whatever happened, the producer must never be left blocked on a
        # queue nobody is reading: on the interrupted path this thread
        # stops consuming while the feeder is still mid-sentence.
        _drain_pcm(pcm_queue)
        loop.call_soon_threadsafe(levels_queue.put_nowait, None)


def _drain_pcm(pcm_queue: queue.Queue[bytes | None]) -> None:
    while True:
        try:
            pcm_queue.get_nowait()
        except queue.Empty:
            return


class VoiceManager(IVoice, IManager):
    """Owns the STT model and the TTS client. Constructed once in
    ``backend/bootstrap.py`` and shared; the model is loaded once in
    ``initialize()`` (not per-call — reloading per request would pay the
    ~1s warm-load cost on every single utterance).
    """

    def __init__(
        self,
        model_cache_dir: Path,
        tts: ITextToSpeech,
        cloud_stt: ISpeechToText | None = None,
    ) -> None:
        self._model_cache_dir = model_cache_dir
        self._model: WhisperModel | None = None
        # Injected, never constructed here: the speaking engine holds the
        # API key, and this manager's "no credential surface" property is
        # asserted structurally (tests/unit/test_voice_boundary.py).
        self._tts = tts
        # Optional second EAR, for the one language the local model cannot
        # do (Phase 11). Optional rather than required so a hermetic test —
        # or an owner with no key — still gets a working English/Russian
        # assistant instead of no assistant.
        self._cloud_stt = cloud_stt
        # The stop flag of the utterance playing right now, or None. There
        # is one pair of speakers, so there is at most one of these; a
        # second speak_and_play while one is in flight would replace it,
        # which is the correct behaviour for a device that can only play
        # one thing at a time.
        self._stop_current: threading.Event | None = None

    # ------------------------------------------------------------------
    # IManager lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        self._model_cache_dir.mkdir(parents=True, exist_ok=True)
        # Loading (disk I/O + CPU) off the event loop, same reasoning as
        # every per-call use of the model below.
        self._model = await asyncio.to_thread(
            WhisperModel,
            _MODEL_NAME,
            device="cpu",
            compute_type="int8",
            download_root=str(self._model_cache_dir),
        )
        logger.info(
            "voice manager initialized",
            extra={"event": "VoiceManagerInitialized", "model": _MODEL_NAME},
        )

    async def shutdown(self) -> None:
        self._model = None

    async def health(self) -> dict[str, Any]:
        """STT is healthy iff the model is loaded; TTS is healthy iff the
        speaking engine has a credential.

        **Weaker than it was, deliberately (Phase 10).** This used to prove
        real network reachability by synthesizing the word "ok" on every
        call. That was free with the previous engine; Charon costs a
        rate-limited session per synthesis, and the HUD polls health every
        few seconds — proving the voice works by exhausting the quota it
        needs is a worse check than not proving it. What is still real:
        this reports the engine's ACTUAL state, never a hardcoded string,
        and a missing key (the failure that actually happens at startup) is
        still caught. A quota or network failure now surfaces where it
        occurs — as a ``SynthesisError`` on the utterance that hit it.
        """
        stt_ok = self._model is not None
        tts_ok = self._tts.is_available
        healthy = stt_ok and tts_ok
        return {
            "status": "healthy" if healthy else "unhealthy",
            "stt": {"status": "healthy" if stt_ok else "unhealthy", "model": _MODEL_NAME},
            "tts": {"status": "healthy" if tts_ok else "unhealthy", "voice": self._tts.voice},
        }

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        return {
            "model": _MODEL_NAME,
            "languages": sorted(_SUPPORTED_LANGUAGES),
            "voice": self._tts.voice,
            "loaded": self._model is not None,
        }

    # ------------------------------------------------------------------
    # IVoice
    # ------------------------------------------------------------------

    async def transcribe(
        self, audio_bytes: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> TranscriptionResult:
        if not audio_bytes:
            # No audio at all has no speech regardless of manager lifecycle
            # state — trivially true, so this never needs the model loaded.
            return TranscriptionResult(text="", language=None)

        if self._should_use_cloud(language):
            # ``prompt`` is a local-decoder knob and is dropped here rather
            # than approximated — see IVoice. Nothing routes to the cloud
            # WITH a prompt today (the one prompted caller pins itself to
            # the local engine on purpose), so this drops nothing in
            # practice; it is stated so that a future caller that does
            # cannot be surprised.
            return await self._transcribe_via_cloud(audio_bytes, language)

        if self._model is None:
            raise TranscriptionError("voice manager is not initialized")
        try:
            text, detected = await asyncio.to_thread(
                self._transcribe_sync, audio_bytes, language, prompt
            )
        except Exception as exc:  # noqa: BLE001 - normalized, never crashes the app
            raise TranscriptionError(f"could not transcribe audio: {exc}") from exc
        return TranscriptionResult(text=text, language=detected)

    def _should_use_cloud(self, language: str | None) -> bool:
        """Uzbek goes to the cloud engine; everything else stays local.

        Routing on the CALLER's stated language, not on anything detected
        from the audio, is the only option available: knowing the language
        of speech requires transcribing it, which is the thing being
        routed. In practice the caller does know — it is the owner's own
        remembered preference.

        Falls back to local when no cloud engine is configured. That yields
        a poor Uzbek transcript rather than an error, which is the better
        failure: the owner hears a wrong answer they can correct, instead
        of an assistant that refuses to listen.
        """
        if language != _CLOUD_STT_LANGUAGE:
            return False
        return self._cloud_stt is not None and self._cloud_stt.is_available

    async def _transcribe_via_cloud(
        self, audio_bytes: bytes, language: str | None
    ) -> TranscriptionResult:
        assert self._cloud_stt is not None
        text = await self._cloud_stt.transcribe(
            audio_bytes, mime_type=_CAPTURE_MIME_TYPE, language=language
        )
        # An empty transcript is silence, and silence has no language —
        # matching the local path's contract exactly, so callers cannot
        # tell which engine answered.
        return TranscriptionResult(text=text, language=language if text else None)

    def _transcribe_sync(
        self, audio_bytes: bytes, language: str | None, prompt: str | None = None
    ) -> tuple[str, str | None]:
        assert self._model is not None
        # language=None means auto-detect (faster-whisper's own default);
        # a value FORCES that language, skipping auto-detect entirely — the
        # only way to get usable Uzbek output (see the module docstring).
        # initial_prompt=None likewise leaves the decoder unconditioned,
        # which is the right default for dictation; see IVoice for why a
        # prompt is dangerous anywhere the caller cannot check the answer.
        segments, info = self._model.transcribe(
            io.BytesIO(audio_bytes),
            vad_filter=_VAD_FILTER,
            language=language,
            initial_prompt=prompt,
        )
        parts = [segment.text.strip() for segment in segments]
        text = " ".join(p for p in parts if p)
        detected = language if language is not None else info.language
        return text, (detected if text else None)

    def _resolve_language(self, text: str, language: str | None) -> str:
        """A SUPPORTED language from the caller always wins; anything else
        means we have no usable signal, so the text decides.

        "Anything else" deliberately includes an unsupported code, not just
        None/"auto". Under the "Auto" toggle the frontend forwards whatever
        Whisper detected — and Whisper's detection on Uzbek speech is a
        documented failure (it reports Albanian, Bengali, Persian; see this
        module's Multi-language note). Those codes name languages the
        speaking engine would then be told to pronounce, which is worse
        than telling it nothing. Detecting from the text instead is
        strictly better: a code we cannot honour is not evidence about the
        language, it is the absence of evidence.
        """
        if language in _SUPPORTED_LANGUAGES:
            return language
        return _detect_language(text)

    async def synthesize(self, text: str, *, language: str | None = None) -> bytes:
        stripped = text.strip()
        if not stripped:
            return b""
        resolved = self._resolve_language(stripped, language)
        chunks = [chunk async for chunk in self._tts.stream(stripped, language=resolved)]
        pcm = b"".join(chunks)
        if not pcm:
            return b""
        return _to_wav(pcm, self._tts.sample_rate)

    async def speak_and_play(
        self, text: str, *, language: str | None = None
    ) -> AsyncIterator[list[float]]:
        """Synthesizes ``text`` and plays it through the system's own audio
        output (Phase 7.1). Yields each played chunk's 8 real band levels,
        for the HUD's central visualization; the caller (the ``/ws`` route)
        forwards each one as an ``audio_level`` message and sends
        ``speech_done`` once this generator ends.

        **Streams rather than reusing ``synthesize()`` (Phase 10).** It used
        to call ``synthesize()`` and play the finished bytes, which was the
        simpler shape and cost nothing when synthesis took ~1.4s. Charon
        takes ~4-5s to finish a sentence but starts emitting audio at
        ~2.0-2.5s, so playing the completed result would make the owner
        wait roughly twice as long as necessary before hearing anything.
        The two paths still share one engine and one language resolution —
        what differs is only whether the audio is accumulated first.
        """
        stripped = text.strip()
        if not stripped:
            return
        resolved = self._resolve_language(stripped, language)

        loop = asyncio.get_running_loop()
        pcm_queue: queue.Queue[bytes | None] = queue.Queue()
        levels_queue: asyncio.Queue[list[float] | None] = asyncio.Queue()
        stop = threading.Event()
        self._stop_current = stop

        async def feed() -> None:
            """Hands engine chunks to the playback thread. The sentinel goes
            in a ``finally`` so a synthesis failure still ENDS playback
            rather than leaving the thread blocked on a queue forever; the
            exception itself is re-raised to the caller below.

            Stops pulling once interrupted: the rest of a sentence nobody
            will hear is still a paid synthesis call.
            """
            try:
                async for chunk in self._tts.stream(stripped, language=resolved):
                    if stop.is_set():
                        break
                    pcm_queue.put(chunk)
            finally:
                pcm_queue.put(None)

        feeder = asyncio.create_task(feed())
        playback = asyncio.create_task(
            asyncio.to_thread(
                _play_stream_and_report,
                pcm_queue,
                self._tts.sample_rate,
                loop,
                levels_queue,
                stop,
            )
        )
        try:
            while True:
                levels = await levels_queue.get()
                if levels is None:
                    break
                yield levels
        finally:
            # Set unconditionally, not only on the interrupted path: if the
            # CONSUMER goes away (the generator is closed early, or its task
            # is cancelled) the thread would otherwise keep playing to an
            # audience of nobody, and the await below would block until it
            # finished the whole sentence.
            stop.set()
            await playback
            self._stop_current = None
            # Awaited last and un-suppressed: if synthesis failed, the
            # caller must see SynthesisError rather than a silent early end
            # that looks like a very short utterance.
            await feeder

    def stop_speaking(self) -> None:
        """Cut the reply that is playing right now, if any.

        Synchronous and safe to call from anywhere: setting a
        ``threading.Event`` is exactly the operation that crosses the event
        loop / playback thread boundary without coordination. A no-op when
        nothing is speaking, so the caller never has to check first — which
        matters because the caller is a barge-in watcher racing the end of
        the utterance it is trying to interrupt.
        """
        stop = self._stop_current
        if stop is not None and not stop.is_set():
            stop.set()
            logger.info("speech interrupted", extra={"event": "TtsInterrupted"})
