"""Outbound rate limiting (COWORK_ZONE.md §12, SECURITY.md §21).

§12: "Per-channel outbound is serialized through a token-bucket limiter
in ``ChannelManager`` — bursts queue rather than trip vendor bans."

Two words in that sentence decide the design.

**Queue, not drop.** A limiter that rejects over-limit sends would turn
"you are replying too fast" into "that reply was lost" — and the caller
is an agent mid-conversation, not a browser that can retry. So
``acquire()`` waits. The cost of waiting is latency; the cost of dropping
is a peer who never gets an answer.

**Serialized.** Acquisition is under a lock, so two coroutines cannot
both observe the same last token. The lock also makes ordering FIFO,
which matters more than it first appears: without it, two replies to one
thread could reach the vendor out of order, and a conversation that
answers a question before acknowledging it reads as a bot.

The clock and sleep are injected. A limiter tested against a real clock
either takes real seconds or asserts nothing — this one is tested against
a fake clock that advances on sleep, so the behaviour under test is the
token arithmetic rather than the machine's timer resolution.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class TokenBucket:
    """One channel's outbound allowance.

    ``capacity`` is the burst: how many sends may go out back-to-back
    after an idle period. ``refill_per_second`` is the sustained rate.
    Telegram's documented guidance (~1 message/second to one chat, ~30/s
    overall) is the kind of number these carry; the values themselves are
    configuration, not policy baked in here.
    """

    def __init__(
        self,
        *,
        capacity: int,
        refill_per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        if refill_per_second <= 0:
            raise ValueError("refill_per_second must be positive")
        self._capacity = float(capacity)
        self._refill_per_second = refill_per_second
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(capacity)
        self._updated = clock()
        self._lock = asyncio.Lock()

    @property
    def available(self) -> float:
        """Tokens available as of the last refill. Observability only —
        acting on this rather than on ``acquire()`` would reintroduce the
        check-then-act race the lock exists to remove."""
        return self._tokens

    async def acquire(self) -> float:
        """Take one token, waiting if none is available.

        Returns how long the caller waited, in seconds. Callers use it to
        publish ``channel.rate_limited`` only when a wait actually
        happened — the event should mean "we were throttled", not "we
        sent something".
        """
        async with self._lock:
            waited = 0.0
            while True:
                self._refill()
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return waited
                # Sleep exactly long enough to mint the missing fraction
                # rather than polling. Under a fake clock this makes the
                # wait computable and therefore assertable.
                delay = (1.0 - self._tokens) / self._refill_per_second
                await self._sleep(delay)
                waited += delay

    def _refill(self) -> None:
        current = self._clock()
        elapsed = current - self._updated
        if elapsed < 0:  # pragma: no cover - monotonic clocks do not go back
            elapsed = 0.0
        self._updated = current
        self._tokens = min(self._capacity, self._tokens + elapsed * self._refill_per_second)
