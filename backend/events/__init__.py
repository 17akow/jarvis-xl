"""Event Bus, Event Dispatcher, and event type definitions. See EVENT_SYSTEM.md.

Public API re-exported here so consumers depend on ``backend.events``
rather than reaching into submodules:

    from backend.events import InProcessEventBus, CoworkEvent, make_event

The ``Event`` envelope and the ``IEventBus`` contract itself live in
``backend/core/interfaces.py``, alongside every other interface and its
DTOs; this package is the implementation and the event-name catalogue.
"""

from backend.events.bus import InProcessEventBus
from backend.events.types import (
    APPROVAL_PATTERN,
    AUTONOMY_PATTERN,
    CHANNEL_PATTERN,
    CHANNEL_SOURCE,
    COWORK_PATTERN,
    COWORK_SOURCE,
    COWORK_TASK_PATTERN,
    COWORK_ZONE_PATTERN,
    EVENT_VERSION,
    GOVERNANCE_SOURCE,
    GUARDRAIL_PATTERN,
    RECALL_PATTERN,
    ZONE_STREAM_PATTERNS,
    ChannelEvent,
    CoworkEvent,
    GovernanceEvent,
    make_event,
)

__all__ = [
    "APPROVAL_PATTERN",
    "AUTONOMY_PATTERN",
    "CHANNEL_PATTERN",
    "CHANNEL_SOURCE",
    "COWORK_PATTERN",
    "COWORK_SOURCE",
    "COWORK_TASK_PATTERN",
    "COWORK_ZONE_PATTERN",
    "EVENT_VERSION",
    "GOVERNANCE_SOURCE",
    "GUARDRAIL_PATTERN",
    "RECALL_PATTERN",
    "ZONE_STREAM_PATTERNS",
    "ChannelEvent",
    "CoworkEvent",
    "GovernanceEvent",
    "InProcessEventBus",
    "make_event",
]
