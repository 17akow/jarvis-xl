"""Charon TTS (Phase 10) — the assistant's speaking voice.

**Why this exists as a provider rather than inside the Voice Manager.**
The owner chose the voice by ear, from the Live API's own output: Charon,
the same voice ``gemini_live.py`` already uses for spoken SESSIONS. Before
this module the discrete TTS path spoke with a different engine entirely
(Edge-TTS's ``en-US-GuyNeural``), so the assistant sounded like one person
in a live session and someone else the rest of the time. This module makes
Charon the single voice on every path.

Reaching the Gemini SDK from ``voice_manager.py`` directly would have put
the API key inside the one manager whose "no credential surface" property
is asserted structurally (``tests/unit/test_voice_boundary.py``). Keeping
the client and the key here — exactly where ``gemini_live.py`` already
keeps them — preserves that: the manager receives an ``ITextToSpeech`` and
never learns there is a key at all.

**Why the Live API and not ``gemini-2.5-flash-preview-tts``.** The
dedicated TTS model exposes the same prebuilt voices and is a single REST
call rather than a WebSocket, which would be the more natural shape for
"text in, audio out". It was measured before being rejected: on this
account it produced audio once (3.87s) and then failed repeatedly with
``400 INVALID_ARGUMENT`` ("Model tried to generate text, but it should
only be used for TTS") on the very next identical call. The Live API
answered every request. An unreliable path is not worth a marginally
tidier one, and the Live API is also the exact source the owner picked the
voice FROM, so it reproduces what was approved rather than something
merely similar.

**Measured cost, stated plainly.** Synthesis takes roughly 4-5s end to
end, with the first audio chunk arriving at ~2.0-2.5s; Edge-TTS returned
complete audio in ~1.4s. That is a real regression in responsiveness,
accepted deliberately by the owner in exchange for the voice. It is also
why ``stream()`` yields chunks as they arrive rather than returning
completed bytes: playback can start at the first chunk, so what is
actually *heard* is the first-chunk figure, not the whole-sentence one.

Two later measurements cut that first-chunk wait roughly in half, and both
are recorded next to the code that depends on them: ``_tts_config`` stops
the model deliberating before it reads (2.60s -> 1.82s), and
``_take_session`` pays the connection handshake ahead of time (1.79s ->
1.26s). REUSING a session for a second utterance is still not done and
should not be: it would accumulate prior turns as context, which for a
read-this-aloud engine is a correctness risk. Pre-OPENING a fresh one is a
different thing — the spare has never been spoken to.

**No fallback, by decision.** If Gemini is unreachable or out of quota the
assistant stays silent and the reply remains on screen as text. The owner
asked for this voice always, and silently substituting a different voice
on failure is precisely what "always" rules out.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from google import genai
from google.genai import types

from backend.core.interfaces import ITextToSpeech, SynthesisError
from backend.providers.models import NATIVE_AUDIO
from backend.security.secrets import get_api_key

logger = logging.getLogger(__name__)

# Same keychain entry as the other two Gemini surfaces (text + Live) — one
# account, one key, three modalities. See ``gemini_live.py``'s PROVIDER_NAME.
PROVIDER_NAME = "gemini"

# Deliberately identical to ``gemini_live.py``'s session config: this is the
# voice the owner picked, and it was picked from THIS model's output. A
# different native-audio model would be a different-sounding Charon.
_LIVE_MODEL = NATIVE_AUDIO
_VOICE = "Charon"

#: Output PCM format the Live API emits — 24kHz mono int16, raw (no
#: container). Callers that need a file/browser-playable form add the
#: header themselves; see ``VoiceManager.synthesize``.
OUTPUT_SAMPLE_RATE = 24000

# The Live API is a CONVERSATIONAL endpoint: handed a bare sentence it will
# answer it. Without this instruction, "All systems are nominal, sir." came
# back as a reply TO that line (the model taking the owner's part), not a
# reading OF it — observed, not anticipated. This turns the same endpoint
# into a read-aloud engine.
_VERBATIM_INSTRUCTION = """\
You are a text-to-speech engine, not a conversational partner.

Read the user's message aloud EXACTLY as written, word for word, at a \
natural, brisk conversational pace — composed, never slow or drawn out. Do \
not answer it, do not react to it, do not add a greeting, and do not add or \
remove a single word. The message is your script — perform it, nothing else."""

# The pace clause above is load-bearing, not tone-setting. The instruction
# first read "in a calm and composed voice", and the model took that as an
# instruction to slow down: measured on the same sentence, 128 words per
# minute against 162 with the wording below — a 27% difference the owner
# noticed and reported as the voice being slow. Normal conversational speech
# is roughly 150-160 wpm, which is where the current wording lands.
#
# "composed" is kept because dropping it entirely overshoots into hurried;
# the fix was never to ask for speed, it was to stop asking for slowness.

# Uzbek is Latin-script, which is what made the PREVIOUS engine silently
# read it with an English voice (see voice_manager's Phase 6.2 note). Naming
# the language removes any ambiguity for a model that could otherwise take
# Uzbek orthography for misspelled English. Only the three languages this
# assistant supports are named; anything else adds no line at all and lets
# the model judge from the text.
_LANGUAGE_NAMES: dict[str, str] = {"en": "English", "ru": "Russian", "uz": "Uzbek"}


def _tts_config(language: str | None) -> types.LiveConnectConfig:
    """The read-aloud session config: Charon out, no transcription, no
    tools. Deliberately minimal — every field the Live SESSION config
    carries for orchestration (function declarations, resumption, both
    transcription directions) is orchestration this path has no use for.
    """
    instruction = _VERBATIM_INSTRUCTION
    name = _LANGUAGE_NAMES.get(language or "")
    if name is not None:
        instruction += f"\n\nThe text is in {name}. Use that language's natural pronunciation."
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction=instruction,
        # No reasoning before speaking. This is a native-audio CONVERSATIONAL
        # model doing a read-aloud job, and left to itself it thinks first —
        # the SDK says so out loud, returning 'thought' parts alongside the
        # audio. Deliberating over a script it was told to read verbatim buys
        # nothing and costs the owner a silence before every reply.
        #
        # Measured on the same sentence, best of two runs each:
        #     thinking on   2.60s to first audio
        #     budget = 0    1.82s to first audio
        # The spoken audio itself is unchanged in length and character; only
        # the pause in front of it goes away.
        thinking_config=types.ThinkingConfig(thinking_budget=0),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=_VOICE)
            )
        ),
    )


async def _close_quietly(connection: Any) -> None:
    """Close a Live connection, swallowing whatever it says on the way out.

    A connection being torn down has nothing left to tell us that changes
    what happens next, and letting it raise here would turn cleanup into a
    failed utterance.
    """
    with contextlib.suppress(Exception):
        await connection.__aexit__(None, None, None)


class GeminiCharonTTS(ITextToSpeech):
    """Turns text into Charon-voiced PCM over the Gemini Live API."""

    def __init__(self) -> None:
        self._client: genai.Client | None = None
        #: One connection opened AHEAD of the next utterance — see
        #: ``_take_session``. Keyed by language because the language is baked
        #: into the session's system instruction, so a spare opened for
        #: English cannot speak Uzbek.
        self._spare: tuple[str | None, Any, Any] | None = None
        self._prewarm_task: asyncio.Task[None] | None = None

    @property
    def voice(self) -> str:
        return _VOICE

    @property
    def sample_rate(self) -> int:
        return OUTPUT_SAMPLE_RATE

    async def initialize(self) -> None:
        """Build the SDK client from the OS-keychain key. Raises whatever
        ``get_api_key`` raises when no key is stored — a startup-time
        config failure, handled by the caller exactly as ``gemini_live.py``'s
        equivalent is (tolerantly: voice becomes unavailable, the app runs).

        ``api_version="v1beta"`` is pinned explicitly for the same reason
        ``gemini_live.py`` pins it: the SDK already defaults to it today,
        so this is a no-op that stops a future SDK upgrade from silently
        moving this path onto a different API version than the Live
        session it must sound identical to.
        """
        api_key = get_api_key(PROVIDER_NAME)
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(api_version="v1beta")
        )

    @property
    def is_available(self) -> bool:
        """Whether a client exists — i.e. a key was found at startup.

        This is what ``health()`` reports instead of performing a real
        synthesis. The previous engine's health check DID synthesize a
        token word on every poll, which was free there; here every call is
        a rate-limited WebSocket session against a per-minute free-tier
        quota, and the HUD polls health every few seconds. Spending the
        owner's speaking quota to prove the speaker works would break the
        thing it measures.
        """
        return self._client is not None

    async def _open(self, language: str | None) -> tuple[Any, Any]:
        """Open one Live connection and return (context manager, session)."""
        assert self._client is not None
        connection = self._client.aio.live.connect(
            model=_LIVE_MODEL, config=_tts_config(language)
        )
        session = await connection.__aenter__()
        return connection, session

    async def _take_session(self, language: str | None) -> tuple[Any, Any]:
        """The spare if it fits, otherwise a fresh connection.

        **Why a spare at all.** Measured, the handshake is ~0.5s of the wait
        before Charon starts talking (1.79-1.84s cold against 1.26-1.50s on a
        connection already open). Paying it while the PREVIOUS reply is still
        playing makes the next one start noticeably sooner, and the socket
        survives being idle — verified still usable after 10s.

        **Why it is keyed by language.** The language is part of the session's
        system instruction, so a spare opened for English genuinely cannot
        speak Uzbek. A mismatch closes the spare and connects cold rather
        than pronouncing the wrong language quickly.

        A dead spare is not an error: an idle socket may be closed from the
        far end at any time, so this falls back to a cold connect instead of
        failing an utterance the owner is waiting to hear.
        """
        spare, self._spare = self._spare, None
        if spare is not None:
            spare_language, connection, session = spare
            if spare_language == language:
                return connection, session
            await _close_quietly(connection)

        try:
            return await self._open(language)
        except Exception as exc:  # noqa: BLE001 - normalized, never crashes the app
            raise SynthesisError(f"could not open a speech session: {exc}") from exc

    def _schedule_prewarm(self, language: str | None) -> None:
        """Open the next connection in the background. Best-effort by
        design: if it fails, the next utterance simply connects cold."""
        if self._prewarm_task is not None and not self._prewarm_task.done():
            return

        async def warm() -> None:
            try:
                connection, session = await self._open(language)
            except Exception as exc:  # noqa: BLE001 - a cold start is the fallback
                logger.info(
                    "could not pre-open a speech session; the next reply will connect cold",
                    extra={"event": "CharonPrewarmFailed", "error": str(exc)},
                )
                return
            if self._spare is not None:
                # Something else warmed one first — never hold two.
                await _close_quietly(connection)
                return
            self._spare = (language, connection, session)

        self._prewarm_task = asyncio.create_task(warm())

    async def aclose(self) -> None:
        """Release the spare connection. Called at shutdown — an idle socket
        left open would outlive the process's usefulness for it."""
        task, self._prewarm_task = self._prewarm_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        spare, self._spare = self._spare, None
        if spare is not None:
            await _close_quietly(spare[1])

    async def stream(self, text: str, *, language: str | None = None) -> AsyncIterator[bytes]:
        """Yield raw 24kHz mono int16 PCM chunks as the model produces them.

        Chunks are yielded OUTSIDE the error-normalizing ``try`` on purpose:
        an exception raised by whoever is consuming this generator (a
        cancelled playback, say) must propagate as itself, not get
        re-labelled as a synthesis failure that never happened.
        """
        if self._client is None:
            raise SynthesisError("charon tts is not initialized (no API key at startup)")
        stripped = text.strip()
        if not stripped:
            return

        connection, session = await self._take_session(language)
        # Start the next connection now, while this one is busy speaking, so
        # the handshake is already paid for by the time the owner asks again.
        self._schedule_prewarm(language)

        try:
            try:
                await session.send_client_content(
                    turns={"parts": [{"text": stripped}]}, turn_complete=True
                )
                messages = session.receive()
            except Exception as exc:  # noqa: BLE001 - normalized, never crashes the app
                raise SynthesisError(f"could not synthesize speech: {exc}") from exc

            while True:
                try:
                    message = await anext(messages)
                except StopAsyncIteration:
                    break
                except Exception as exc:  # noqa: BLE001 - normalized
                    raise SynthesisError(f"speech stream failed: {exc}") from exc

                if message.data:
                    yield message.data
                content = message.server_content
                if content is not None and content.turn_complete:
                    break
        finally:
            await connection.__aexit__(None, None, None)
