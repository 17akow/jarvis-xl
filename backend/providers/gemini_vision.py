"""Looking at an image (Phase 12) — Gemini's multimodal input.

The fifth Gemini adapter, and the split is the same one every time: this
file holds the SDK and the key so ``backend/tools/screen.py`` — which
captures the owner's screen and is therefore the single most
privacy-sensitive tool in the project — never touches the secret store.

**Kept deliberately narrow.** One method: bytes plus a question, out comes
a sentence. It does not capture anything, does not decide when looking is
appropriate, and holds no state between calls. Everything about WHEN a
screenshot may be taken and what happens to it lives in the tool, where
the governance is; this side is only the eye.
"""

from __future__ import annotations

import asyncio
import logging
from typing import cast

from google import genai
from google.genai import types

from backend.core.interfaces import IVision, VisionError
from backend.providers.models import FLASH
from backend.security.secrets import get_api_key

logger = logging.getLogger(__name__)

PROVIDER_NAME = "gemini"

_MODEL = FLASH

#: An image is a large upload on a home connection; a screenshot of a 4K
#: display more so. Longer than the text paths for that reason alone.
_REQUEST_TIMEOUT_SECONDS = 45.0

#: The instruction that makes this useful out loud rather than a caption
#: contest. "Read it out" matters most: the owner is usually asking about
#: TEXT on screen — an error, a number, a name — and a model left to its
#: own devices describes the layout instead of reading the words.
_INSTRUCTION = (
    "You are looking at a screenshot of the owner's screen. Answer their "
    "question about it directly and specifically. If the answer is text on "
    "screen — an error message, a number, a name, a line of code — read it "
    "out exactly rather than describing where it is. If what they asked "
    "about is not visible, say so plainly instead of guessing. Keep it to "
    "a few sentences; this will usually be read aloud."
)


class GeminiVision(IVision):
    """Image understanding through the Gemini SDK."""

    def __init__(self) -> None:
        self._client: genai.Client | None = None

    @property
    def is_available(self) -> bool:
        return self._client is not None

    async def initialize(self) -> None:
        try:
            self._client = genai.Client(api_key=get_api_key(PROVIDER_NAME))
        except Exception as exc:  # noqa: BLE001 - a missing key must not stop the app
            logger.warning(
                "vision unavailable — no usable Gemini credential",
                extra={"event": "VisionUnavailable", "error": str(exc)},
            )
            self._client = None

    async def describe(self, image: bytes, *, mime_type: str, question: str) -> str:
        if not image:
            raise VisionError("There was no image to look at.")
        client = self._client
        if client is None:
            raise VisionError("Vision is unavailable — no Gemini credential is configured.")

        asked = question.strip() or "What is on this screen?"
        try:
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=_MODEL,
                    # cast for the same reason gemini.py's does: a plain
                    # list[Part] IS a valid runtime ContentListUnion, but
                    # mypy's list generic is invariant so a concretely-typed
                    # list will not statically unify with the union. Zero
                    # runtime effect.
                    contents=cast(
                        "types.ContentListUnion",
                        [
                            types.Part.from_bytes(data=image, mime_type=mime_type),
                            types.Part.from_text(text=asked),
                        ],
                    ),
                    config=types.GenerateContentConfig(system_instruction=_INSTRUCTION),
                ),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise VisionError(
                f"Looking at the screen took longer than {_REQUEST_TIMEOUT_SECONDS:.0f}s."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalized; no SDK type escapes
            raise VisionError(f"Could not look at the image: {exc}") from exc

        described = (response.text or "").strip()
        # Never logged with the answer in it: the answer is a description of
        # whatever was on the owner's screen, which is the one thing this
        # whole tool is careful about.
        logger.info(
            "image described",
            extra={"event": "VisionDescribed", "chars": len(described)},
        )
        if not described:
            raise VisionError("The model returned no description.")
        return described
