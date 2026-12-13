"""In-process Event Bus — the ``IEventBus`` implementation.

EVENT_SYSTEM.md §2 lays out Producer → Bus → Dispatcher → Subscribers.
This module implements that pipeline for a single process, which is what
this application is: one FastAPI process, one desktop user. §24 lists a
distributed bus, a persistent event store, a dead-letter queue and event
replay as *future* enhancements, so none of them are built here.

**What is actually enforced, not just documented:**

- **Immutability** (§8, §25) — ``Event`` is a frozen dataclass.
- **Idempotency by event ID** (§20) — a republished event ID is dropped
  rather than delivered twice. Backed by a bounded FIFO of recent IDs,
  because an unbounded set in a long-running process is a memory leak.
- **Subscriber isolation** (§21, §25) — every handler runs inside its
  own ``try``; one raising never reaches the publisher or the other
  subscribers.
- **Every event is logged** (§25) — with correlation ID, via the
  structured logger.

**Retry is deliberately not implemented.** §19 specifies exponential
backoff for retryable failures and §21 shows Handler Failure → Retry →
DLQ. Both describe delivery to something that can be *transiently*
unavailable — a network peer, a service. An in-process handler failing
is a bug in that handler, and retrying it immediately re-runs the same
failure. The retryable class §19 names (network errors, timeouts,
service unavailable) belongs to work that talks to the outside world,
and that retry — with the exponential backoff §19 asks for — lives on
the Zone Board instead (``zone_board.py``'s ``attempt_count`` /
``max_attempts`` / backoff schedule). Stated here so the omission reads
as a decision rather than an oversight.

**Delivery is sequential, awaited, and in registration order.** Not
concurrent: §18 requires that events from the same source maintain
order, and a publisher awaiting ``publish()`` should know its
subscribers have run before it continues (the WebSocket stream depends
on this to avoid reordering the timeline). Handlers must therefore not
block the event loop — a slow handler should hand off to its own task.
"""

from __future__ import annotations

import logging
from collections import OrderedDict

from backend.core.interfaces import Event, EventHandler, IEventBus

logger = logging.getLogger(__name__)

# How many recently-seen event IDs to remember for idempotency. Bounded
# on purpose (see module docstring): 4096 is far more than the number of
# events that can be in flight at once here, so in practice the window
# never drops an ID that could still be redelivered.
_SEEN_EVENT_CAPACITY = 4096


class InProcessEventBus(IEventBus):
    """A single-process, async, in-memory Event Bus.

    Subscriptions are keyed by pattern: either an exact event type
    (``"cowork.task.completed"``) or a trailing-``*`` prefix
    (``"cowork.task.*"``, ``"*"``). A handler registered under a prefix
    receives every event whose type starts with it — which is how the
    UI's event stream subscribes to a whole category (§17: multiple
    subscribers may receive the same event).
    """

    def __init__(self) -> None:
        # Insertion-ordered so delivery order is registration order.
        self._exact: dict[str, list[EventHandler]] = {}
        self._prefix: dict[str, list[EventHandler]] = {}
        # Bounded FIFO of event IDs already published (§20). OrderedDict
        # rather than a set so the oldest can be evicted in O(1).
        self._seen: OrderedDict[str, None] = OrderedDict()

    # ------------------------------------------------------------------
    # IEventBus
    # ------------------------------------------------------------------

    async def publish(self, event: Event) -> None:
        """Record the event, log it, then dispatch it.

        Returns without dispatching if this event ID has already been
        published (§20). Never raises on subscriber failure (§21).
        """
        if event.event_id in self._seen:
            logger.debug(
                "duplicate event dropped",
                extra={
                    "event": "EventDuplicateDropped",
                    "event_type": event.event_type,
                    "event_id": event.event_id,
                    "correlation_id": event.correlation_id,
                },
            )
            return
        self._remember(event.event_id)

        # §25: "Events must be logged." Payload is deliberately NOT
        # logged — §23 forbids exposing sensitive data, and a payload is
        # publisher-controlled. Type, IDs and source are enough to trace.
        logger.info(
            "event published",
            extra={
                "event": "EventPublished",
                "event_type": event.event_type,
                "event_id": event.event_id,
                "source": event.source,
                "correlation_id": event.correlation_id,
                "trace_id": event.trace_id,
            },
        )
        await self.dispatch(event)

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        """Register ``handler`` for an exact type or a trailing-``*`` prefix."""
        table, key = self._route(event_type)
        handlers = table.setdefault(key, [])
        if handler not in handlers:
            handlers.append(handler)

    def unsubscribe(self, event_type: str, handler: EventHandler) -> None:
        """Remove a handler. A no-op if it was never registered."""
        table, key = self._route(event_type)
        handlers = table.get(key)
        if not handlers:
            return
        try:
            handlers.remove(handler)
        except ValueError:
            return
        if not handlers:
            del table[key]

    async def dispatch(self, event: Event) -> None:
        """Deliver to every matching subscriber, isolating failures.

        Bypasses the idempotency record on purpose: ``publish`` is the
        guarded entry point, ``dispatch`` is the delivery mechanism a
        redelivery path would reuse.
        """
        for handler in self._resolve(event.event_type):
            try:
                await handler(event)
            except Exception:  # noqa: BLE001 - §21: isolate subscriber failures
                # logger.exception, not a re-raise: "The failure of one
                # subscriber must not interrupt others" (§21/§25). The
                # traceback goes to the log, where a DLQ would consume it
                # once §24's dead-letter queue exists.
                logger.exception(
                    "event handler failed",
                    extra={
                        "event": "EventHandlerFailed",
                        "event_type": event.event_type,
                        "event_id": event.event_id,
                        "handler": getattr(handler, "__qualname__", repr(handler)),
                        "correlation_id": event.correlation_id,
                    },
                )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _route(self, event_type: str) -> tuple[dict[str, list[EventHandler]], str]:
        """Pick the subscription table and key for a pattern.

        ``"cowork.task.*"`` -> prefix table under ``"cowork.task."``;
        ``"*"`` -> prefix table under ``""`` (matches everything);
        anything else -> exact table under the literal type.
        """
        if event_type.endswith("*"):
            return self._prefix, event_type[:-1]
        return self._exact, event_type

    def _resolve(self, event_type: str) -> list[EventHandler]:
        """Every handler matching ``event_type``, exact matches first."""
        matched: list[EventHandler] = list(self._exact.get(event_type, ()))
        for prefix, handlers in self._prefix.items():
            if event_type.startswith(prefix):
                matched.extend(handlers)
        return matched

    def _remember(self, event_id: str) -> None:
        """Record an event ID, evicting the oldest past capacity."""
        self._seen[event_id] = None
        while len(self._seen) > _SEEN_EVENT_CAPACITY:
            self._seen.popitem(last=False)

    # ------------------------------------------------------------------
    # Introspection (health/status surfaces; not part of IEventBus)
    # ------------------------------------------------------------------

    def subscription_count(self) -> int:
        """Total registered handlers — for health payloads and tests."""
        return sum(len(h) for h in self._exact.values()) + sum(
            len(h) for h in self._prefix.values()
        )
