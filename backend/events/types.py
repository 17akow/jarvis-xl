"""Event type names and the event factory.

The ``Event`` envelope and ``IEventBus`` contract live in
``backend/core/interfaces.py`` alongside every other interface and its
DTOs; this module holds the *catalogue* — the concrete event type names
the Cowork Zone publishes (COWORK_ZONE.md §9) — and ``make_event()``,
which fills in the fields no caller should have to remember.

Why names are an enum rather than bare strings: a typo in
``"cowork.task.compelted"`` publishes successfully and is never
received, and nothing fails loudly. Enum members make the catalogue
greppable and the typo a NameError.

The Zone, Board and Channel categories from §9 are defined here. The
Content and Governance categories belong to later rollout phases (§18)
and are deliberately absent — declaring event names for subsystems that
cannot yet publish them would document capability that does not exist.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from backend.core.interfaces import Event
from backend.core.logging import get_correlation_id


class CoworkEvent(StrEnum):
    """Cowork Zone event type names, verbatim from COWORK_ZONE.md §9."""

    # Zone
    ZONE_STARTED = "cowork.zone.started"
    ZONE_PAUSED = "cowork.zone.paused"
    ZONE_KILLED = "cowork.zone.killed"
    ZONE_HEALTH_DEGRADED = "cowork.zone.health_degraded"

    # Board
    TASK_CREATED = "cowork.task.created"
    TASK_CLAIMED = "cowork.task.claimed"
    TASK_COMPLETED = "cowork.task.completed"
    TASK_FAILED = "cowork.task.failed"
    TASK_ESCALATED = "cowork.task.escalated"
    TASK_LEASE_EXPIRED = "cowork.task.lease_expired"


class ChannelEvent(StrEnum):
    """Channel event type names, verbatim from COWORK_ZONE.md §9.

    **No message bodies travel on these.** §9's payload rule sends
    sensitive content by reference, and inbound text is both the peer's
    private message and attacker-controllable data (§14) — an event bus
    fans it out to every subscriber, including a WebSocket the browser
    holds open. So these carry ids: channel, thread id, message id. A
    subscriber that needs the text reads the row it is entitled to read.
    """

    MESSAGE_RECEIVED = "channel.message.received"
    MESSAGE_SENT = "channel.message.sent"
    SEND_FAILED = "channel.send.failed"
    RATE_LIMITED = "channel.rate_limited"
    MESSAGE_RECALLED = "message.recalled"
    """§9 files this under Governance rather than Channel, and its name
    has neither prefix. Published by ChannelManager because that is the
    component that performs the withdrawal, and matched by the
    ``message.*`` pattern the UI stream now carries — the name is §9's,
    so the subscription bends rather than the event."""
    """Published only when a send actually waited on the limiter. An
    event that fired on every send would mean "a message went out",
    which is what channel.message.sent already means."""


class GovernanceEvent(StrEnum):
    """Governance event type names, from COWORK_ZONE.md §9.

    Like the channel events, these carry ids and verdicts — never the
    draft text. A draft is a message about to be sent in the owner's
    name; the event stream reaches every open browser tab, and the text
    itself lives in ``approval_requests`` and ``cowork_audit`` where it
    can be read by something entitled to read it.

    Two of §9's Governance names are deliberately absent.
    ``autonomy.level.changed`` is published by promotion and demotion,
    and ``message.recalled`` by the recall window — both belong to the
    phase that builds them. An event name nothing can publish documents
    capability that does not exist.
    """

    DECISION_MADE = "autonomy.decision.made"
    LEVEL_CHANGED = "autonomy.level.changed"
    """A **persisted** change: a peer clearing shadow mode, or a tier
    granted by hand. Deliberately not published for a quota or denylist
    demotion — §7.3 calls those automatic "until reset", so they are
    states the next decision recomputes rather than changes to a level
    (§26.3). A transient demotion is visible as an ``autonomy.decision.made``
    carrying the lowered level and its reason."""
    GUARDRAIL_VIOLATION = "guardrail.violation"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_REJECTED = "approval.rejected"


# Subscription patterns (see IEventBus.subscribe's trailing-* support).
COWORK_ZONE_PATTERN = "cowork.zone.*"
COWORK_TASK_PATTERN = "cowork.task.*"
COWORK_PATTERN = "cowork.*"
CHANNEL_PATTERN = "channel.*"
AUTONOMY_PATTERN = "autonomy.*"
GUARDRAIL_PATTERN = "guardrail.*"
APPROVAL_PATTERN = "approval.*"
RECALL_PATTERN = "message.*"

ZONE_STREAM_PATTERNS = (
    COWORK_PATTERN,
    CHANNEL_PATTERN,
    AUTONOMY_PATTERN,
    GUARDRAIL_PATTERN,
    APPROVAL_PATTERN,
    RECALL_PATTERN,
)
"""What the UI's zone timeline subscribes to (§15).

Several patterns rather than one because the bus matches a single
trailing ``*`` and these are sibling roots, not nested ones. §9's
Governance category is itself three roots — ``autonomy.``, ``guardrail.``
and ``approval.`` — which is a property of the names §9 chose, not a
design decision here. Named in one tuple so a future category joins the
timeline by being added to it rather than by finding every subscriber.
"""

# ``source`` value for events this manager publishes (EVENT_SYSTEM.md §8;
# §23 requires the source be verifiable, so it is set by the publisher,
# never taken from a payload).
COWORK_SOURCE = "cowork_manager"
CHANNEL_SOURCE = "channel_manager"
GOVERNANCE_SOURCE = "telegram_agent"

EVENT_VERSION = "1.0"


def make_event(
    event_type: CoworkEvent | ChannelEvent | GovernanceEvent | str,
    *,
    source: str,
    payload: Mapping[str, Any],
    correlation_id: str | None = None,
    trace_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Event:
    """Build an ``Event`` with the fields every event must carry.

    ``event_id`` is a fresh UUID4 — it is the idempotency key
    (EVENT_SYSTEM.md §20), so it must be unique per *publication*, not
    per logical occurrence.

    ``correlation_id`` defaults to the ambient request correlation ID
    (``backend/core/logging.py``'s ContextVar, set per request by
    ``CorrelationIdMiddleware``). That default is what makes
    COWORK_ZONE.md §13's traceability requirement work without every
    call site threading the value by hand.

    ``trace_id`` defaults to the correlation ID. COWORK_ZONE.md §9
    requires both fields but does not define a distinct tracing
    provider, and this project has no distributed tracer yet; making
    them equal is honest (the trace is the correlation chain) and
    leaves the field in place for a real tracer to fill later. Stated
    here rather than left for a reader to infer from equal values.
    """
    resolved_correlation = correlation_id or get_correlation_id() or str(uuid.uuid4())
    return Event(
        event_id=str(uuid.uuid4()),
        event_type=str(event_type),
        timestamp=datetime.now(UTC),
        source=source,
        payload=dict(payload),
        correlation_id=resolved_correlation,
        trace_id=trace_id or resolved_correlation,
        version=EVENT_VERSION,
        metadata=dict(metadata) if metadata else {},
    )
