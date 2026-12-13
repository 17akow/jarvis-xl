"""One retry, when the provider itself said how long to wait.

**Why this exists.** A short rate limit is a burst, not a wall: the owner
asks two things in quick succession, the second gets a 429, and Jarvis goes
silent — no reply, no speech, nothing — for something that would have
cleared in a few seconds. It takes out the whole assistant at once, because
the LLM, the Charon voice and the Uzbek ear are all the same key.

**But the limit this project actually hits is a DAY, and that is worth
being precise about**, because an earlier version of this note guessed
"per-minute" from the metric name and was wrong. The full error names the
quota::

    quotaMetric: generativelanguage.googleapis.com/
                 generate_content_free_tier_requests
    quotaId:     GenerateRequestsPerDayPerProjectPerModel-FreeTier
    quotaValue:  20

Twenty generate_content calls PER DAY, per project, per model. No amount of
waiting inside one turn recovers that, and the advised delays that come
with it (37s, 25s — measured) are longer than anyone will stand in front of
a silent assistant. Which is exactly what ``_MAX_WAIT_S`` is for: on the
daily wall this module correctly declines to wait and reports instead,
verified live. The retry is for the genuinely short limits that also exist;
it is not, and cannot be, a way around an exhausted day.

**Why it retries only once, and only when told to.** Two rules, both
load-bearing:

*Only on an advised delay.* ``LLMRateLimitError.retry_after`` is parsed
from what the provider actually said. If it did not say, this re-raises
immediately rather than picking a number — guessing is how a rate limit
turns into a hang, and an error the owner can see beats a silence they
cannot explain.

*Only once.* A second 429 after waiting exactly as long as instructed is
not a burst, it is an exhausted quota, and hammering it neither helps nor
is polite.

**Why the wait is capped.** This is a VOICE assistant: every second of the
wait is silence in a room, with nothing on screen to say why. A few seconds
is recoverable and much better than failing. A minute is not — the owner
will have concluded it is broken and walked away, and they would rather
have been told. ``_MAX_WAIT_S`` is where that line is drawn.

**Not a failover.** It retries the SAME provider. Switching to Claude on a
rate limit would be the obvious other move and it is deliberately not done
here: ``backend/services/router.py`` documents that a provider change is
something the owner is ASKED about rather than switched into silently, and
a quota error is not consent.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import TypeVar

from backend.core.llm_exceptions import LLMRateLimitError

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: Longest advised delay worth waiting out rather than reporting. See the
#: module note: this is a room with a person in it, not a batch job.
_MAX_WAIT_S = 20.0

#: Providers state the delay in prose rather than a structured field on the
#: exception we get. Seen from Gemini: "Please retry in 13.078256501s."
#: Anthropic and OpenAI both use "retry after 5 seconds" phrasing. One
#: pattern covers them because the only thing that varies is the unit word.
_RETRY_AFTER = re.compile(
    r"retry(?:\s+again)?\s+(?:in|after)\s+([0-9]+(?:\.[0-9]+)?)\s*(s\b|sec|second)",
    re.IGNORECASE,
)


def parse_retry_after(message: str) -> float | None:
    """The delay the provider asked for, in seconds, or None if it did not
    say. Never raises — an unparseable message is simply "did not say"."""
    match = _RETRY_AFTER.search(message)
    if match is None:
        return None
    try:
        seconds = float(match.group(1))
    except ValueError:  # pragma: no cover - the regex already guarantees a number
        return None
    return seconds if seconds >= 0 else None


async def with_rate_limit_retry(call: Callable[[], Awaitable[T]], *, provider: str) -> T:
    """Run ``call``; on a rate limit that named a delay, wait it out once.

    ``call`` is a factory rather than an awaitable because the retry needs
    to build a SECOND one — an awaitable can only be awaited once, and
    passing one here would make the retry path raise ``RuntimeError``
    instead of retrying.
    """
    try:
        return await call()
    except LLMRateLimitError as exc:
        delay = exc.retry_after
        if delay is None:
            logger.info(
                "rate limited with no advised delay — not retrying",
                extra={"event": "LLMRateLimitNoDelay", "provider": provider},
            )
            raise
        if delay > _MAX_WAIT_S:
            logger.info(
                "rate limited for longer than we are willing to stand silent",
                extra={
                    "event": "LLMRateLimitTooLong",
                    "provider": provider,
                    "advised_s": round(delay, 2),
                    "max_s": _MAX_WAIT_S,
                },
            )
            raise
        logger.info(
            "rate limited — waiting the advised delay and trying once more",
            extra={
                "event": "LLMRateLimitRetrying",
                "provider": provider,
                "advised_s": round(delay, 2),
            },
        )
        await asyncio.sleep(delay)

    # Outside the handler on purpose: a second failure should surface as
    # itself, not chained to the first as "during handling of the above".
    return await call()
