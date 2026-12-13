"""Web search (Phase 12) — Gemini's own Google Search grounding.

**Why this, rather than a search API.** The alternative was a dedicated
search key (Brave, Tavily, SerpAPI) plus a page fetcher plus something to
turn raw HTML into an answer. This needs no new credential: the Gemini key
already in the keychain runs the model, the Charon voice and the Uzbek ear,
and it grounds searches too. One fewer secret to store is worth more here
than provider independence — nothing else in this project would use a
search key.

**It returns a SUMMARY, not pages, and that is the security argument as
much as the convenience one.** A raw-page tool would put attacker-authored
HTML straight into the agent's context, which is the textbook prompt
injection route. The grounded model reads the pages and writes an answer;
what comes back is a paragraph plus the URIs it used. That is still
untrusted — anyone can publish a page — and ``backend/tools/web.py`` says
so where the result is handed on. But it is a much narrower channel than
handing the model whatever a search result happens to contain.

Sources are never dropped. An answer with no ``uri`` is unverifiable, and
an unverifiable web claim is worse than no answer at all: the owner has no
way to tell it from something the model made up. They ride along on every
result and the tool surfaces them.

**Credential isolation, same shape as ``gemini_stt.py`` and
``gemini_tts.py``.** The SDK and the key live here; the governed tool
receives an ``IWebSearch`` and never learns a credential exists.
"""

from __future__ import annotations

import asyncio
import logging

from google import genai
from google.genai import types

from backend.core.interfaces import IWebSearch, WebAnswer, WebSearchError, WebSource
from backend.providers.models import FLASH
from backend.security.secrets import get_api_key

logger = logging.getLogger(__name__)

PROVIDER_NAME = "gemini"

#: The fast general model. Grounding does the expensive part; a larger
#: model would mostly add latency to a summary of pages it did not write.
_MODEL = FLASH

#: Long enough for a real answer, short enough to be spoken aloud without
#: the owner reaching for the interrupt — this tool's most likely caller is
#: a voice turn.
_REQUEST_TIMEOUT_SECONDS = 30.0

#: Asking for an ANSWER, not an essay. Without the brevity instruction the
#: grounded model writes several paragraphs, which is fine on screen and
#: unbearable read out loud.
_INSTRUCTION = (
    "Answer the question using current web results. Be accurate and "
    "specific: include the concrete figures, names and dates that answer "
    "it. Keep it to a short paragraph. If the results do not actually "
    "answer the question, say so plainly rather than guessing."
)


class GeminiWebSearch(IWebSearch):
    """Google Search grounding through the Gemini SDK."""

    def __init__(self) -> None:
        self._client: genai.Client | None = None

    @property
    def is_available(self) -> bool:
        return self._client is not None

    async def initialize(self) -> None:
        """Tolerant, like every other keyed surface here: no key means no
        web search, not a failed startup."""
        try:
            self._client = genai.Client(api_key=get_api_key(PROVIDER_NAME))
        except Exception as exc:  # noqa: BLE001 - a missing key must not stop the app
            logger.warning(
                "web search unavailable — no usable Gemini credential",
                extra={"event": "WebSearchUnavailable", "error": str(exc)},
            )
            self._client = None

    async def search(self, query: str) -> WebAnswer:
        asked = query.strip()
        if not asked:
            raise WebSearchError("A web search needs a question.")
        client = self._client
        if client is None:
            raise WebSearchError(
                "Web search is unavailable — no Gemini credential is configured."
            )

        try:
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=_MODEL,
                    contents=asked,
                    config=types.GenerateContentConfig(
                        system_instruction=_INSTRUCTION,
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                    ),
                ),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise WebSearchError(
                f"The web search did not finish within {_REQUEST_TIMEOUT_SECONDS:.0f}s."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalized; no SDK type escapes
            raise WebSearchError(f"The web search failed: {exc}") from exc

        answer = WebAnswer(
            text=(response.text or "").strip(),
            sources=_sources_of(response),
            queries=_queries_of(response),
        )
        logger.info(
            "web search answered",
            extra={
                "event": "WebSearchAnswered",
                "sources": len(answer.sources),
                "grounded": bool(answer.sources),
            },
        )
        return answer


def _grounding(response: types.GenerateContentResponse) -> types.GroundingMetadata | None:
    if not response.candidates:
        return None
    return response.candidates[0].grounding_metadata


def _sources_of(response: types.GenerateContentResponse) -> tuple[WebSource, ...]:
    """The pages behind the answer.

    Chunks with no ``uri`` are dropped rather than filled in with a
    placeholder: a source you cannot open is not a source, and listing one
    would imply the claim had been checkable when it was not.
    """
    metadata = _grounding(response)
    if metadata is None or not metadata.grounding_chunks:
        return ()
    sources: list[WebSource] = []
    seen: set[str] = set()
    for chunk in metadata.grounding_chunks:
        web = chunk.web
        if web is None or not web.uri or web.uri in seen:
            continue
        seen.add(web.uri)
        sources.append(
            WebSource(
                title=(web.title or web.domain or web.uri),
                uri=web.uri,
                domain=(web.domain or ""),
            )
        )
    return tuple(sources)


def _queries_of(response: types.GenerateContentResponse) -> tuple[str, ...]:
    metadata = _grounding(response)
    if metadata is None or not metadata.web_search_queries:
        return ()
    return tuple(q for q in metadata.web_search_queries if q)
