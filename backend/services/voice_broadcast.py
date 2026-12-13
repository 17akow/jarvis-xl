"""Fan-out from the always-on voice loop to whatever HUDs are watching.

**The structural problem this solves.** Every earlier voice path hung off
one WebSocket, so "who do I tell?" never came up — the answer was always
"the connection that asked". The wake-word loop is different by design: it
is process-wide, because there is one microphone and the owner wants to
talk to Jarvis without opening anything first. So the loop has no
connection of its own, while the HUD has no loop of its own, and without
something in between the HUD cannot show that Jarvis is listening.

**Zero, one, or several watchers — all normal.** Jarvis answers whether or
not a window is open, so publishing to nobody is the ordinary case, not a
failure. A subscriber that has gone away is dropped rather than retried:
its socket is already closed, and a voice turn must never be held up by a
browser that closed mid-sentence.

**Deliberately not a general event bus.** It carries the voice loop's own
state and transcripts to the HUD and nothing else. The governed pipeline —
approvals especially — still runs over the owning connection's own socket,
because an approval must be bound to the request it answers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

logger = logging.getLogger(__name__)

Send = Callable[[BaseModel], Awaitable[None]]


class VoiceBroadcast:
    """A registry of connected HUDs, and one ``publish`` to reach them."""

    def __init__(self) -> None:
        self._subscribers: set[Send] = set()

    def subscribe(self, send: Send) -> None:
        self._subscribers.add(send)
        logger.info(
            "hud subscribed to voice events",
            extra={"event": "VoiceBroadcastSubscribed", "subscribers": len(self._subscribers)},
        )

    def unsubscribe(self, send: Send) -> None:
        self._subscribers.discard(send)

    @property
    def watcher_count(self) -> int:
        return len(self._subscribers)

    async def publish(self, message: BaseModel) -> None:
        """Deliver to every watcher, dropping the ones that have gone away.

        Sends run concurrently and failures are swallowed per-subscriber: a
        closed socket is the expected way a HUD leaves, and one slow or
        dead watcher must not delay the spoken reply the owner is waiting
        to hear.
        """
        if not self._subscribers:
            return
        targets = list(self._subscribers)
        results = await asyncio.gather(
            *(send(message) for send in targets), return_exceptions=True
        )
        for send, result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                self._subscribers.discard(send)
                logger.info(
                    "dropped a voice subscriber whose send failed",
                    extra={
                        "event": "VoiceBroadcastSubscriberDropped",
                        "error": type(result).__name__,
                    },
                )
