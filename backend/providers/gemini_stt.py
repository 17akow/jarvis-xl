"""Gemini transcription (Phase 11) — the Uzbek half of hearing.

**Why a second STT engine exists at all.** faster-whisper handles English
and Russian well and costs nothing, so it stays. It cannot do Uzbek: that
is not a tuning problem but a measured limitation documented at length in
``backend/managers/voice_manager.py`` — auto-detect names the language
Albanian, Bengali or Persian, and even FORCING ``language="uz"`` returns
phonetic approximations rather than Uzbek orthography, at every model size
up to ``medium``. Only single short words like "Ha" survive, which is why
Uzbek voice was limited to yes/no approvals.

Gemini does it properly. Measured on this project's own synthesized Uzbek,
against the same clips Whisper mangles::

    "Assalomu alaykum janob. Barcha tizimlar meʼyorida ishlamoqda."   exact
    "Assalomu alaykum. Men Javis, sizning yordamchingizman. Ertaga
     soat 10da uchrashuv bo'ladi."                              near-exact

That difference is what makes speaking Uzbek to Jarvis possible at all, so
the second engine earns its keep rather than duplicating the first.

**Why not route everything here.** It would be simpler, and it is the
wrong trade. Every call is a rate-limited request against a free-tier
quota that this project has already exhausted several times in ordinary
use, while Whisper runs locally for free and is accurate for the two
languages it can do. Sending English and Russian here would spend the
owner's Uzbek quota on languages that never needed it.

**Credential isolation, same shape as ``gemini_tts.py``.** The SDK and the
key live here; ``voice_manager.py`` receives an interface and never learns
a credential exists — the property ``tests/unit/test_voice_boundary.py``
asserts structurally.
"""

from __future__ import annotations

import logging
from typing import cast

from google import genai
from google.genai import types

from backend.core.interfaces import ISpeechToText, TranscriptionError
from backend.providers.models import FLASH
from backend.security.secrets import get_api_key

logger = logging.getLogger(__name__)

PROVIDER_NAME = "gemini"

#: The fast general model, not a Live/native-audio one: this is a discrete
#: request/response over a complete clip, so the streaming session models
#: would add latency and quota cost for nothing.
_MODEL = FLASH

#: Asking for a transcript and NOTHING else. Without the second sentence
#: the model tends to answer the recorded question instead of writing it
#: down, which silently turns a transcript into a hallucinated reply.
_INSTRUCTION = (
    "Transcribe this audio exactly, in the language actually spoken. "
    "Output only the transcript — no commentary, no translation, no answer "
    "to anything said in it. If there is no intelligible speech, output nothing."
)

#: Naming the expected language measurably sharpens Uzbek orthography.
_LANGUAGE_NAMES: dict[str, str] = {"en": "English", "ru": "Russian", "uz": "Uzbek"}


class GeminiSpeechToText(ISpeechToText):
    """Transcribes a complete audio clip via the Gemini API."""

    def __init__(self) -> None:
        self._client: genai.Client | None = None

    async def initialize(self) -> None:
        """Build the SDK client from the OS keychain, exactly as
        ``gemini_tts.py`` does — including its tolerant failure contract:
        no key means this engine is unavailable, not that the app dies.
        """
        self._client = genai.Client(api_key=get_api_key(PROVIDER_NAME))

    @property
    def is_available(self) -> bool:
        return self._client is not None

    async def transcribe(self, audio: bytes, *, mime_type: str, language: str | None = None) -> str:
        """The transcript, or ``""`` for a clip with no intelligible speech.

        Silence returning empty rather than raising matters: the voice loop
        captures on a speech threshold, so a door closing can end up here,
        and an exception would turn a non-event into a visible failure.
        """
        if self._client is None:
            raise TranscriptionError("gemini transcription is not initialized")

        prompt = _INSTRUCTION
        if (name := _LANGUAGE_NAMES.get(language or "")) is not None:
            prompt = f"{prompt} The speaker is speaking {name}."

        # cast for the same reason gemini.py casts its ContentListUnion: a
        # mixed [Part, str] list is a valid runtime value for this
        # parameter, but its invariant list generic doesn't unify
        # statically. Zero runtime effect.
        contents = cast(
            "types.ContentListUnion",
            [types.Part.from_bytes(data=audio, mime_type=mime_type), prompt],
        )
        try:
            response = await self._client.aio.models.generate_content(
                model=_MODEL, contents=contents
            )
        except Exception as exc:  # noqa: BLE001 - normalized, never crashes the app
            raise TranscriptionError(f"could not transcribe audio: {exc}") from exc

        text = (response.text or "").strip()
        logger.info(
            "gemini transcription complete",
            extra={
                "event": "GeminiTranscription",
                "language": language,
                "characters": len(text),
            },
        )
        return text
