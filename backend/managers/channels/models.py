"""Channel layer types — import surface, plus the thread record.

Same arrangement, and the same reason, as
``backend/managers/cowork/models.py``: everything appearing in an
``IChannelAdapter`` signature is defined in ``backend/core/interfaces.py``
so the dependency direction DIRECTORY_STRUCTURE.md §14 fixes
(``Managers -> Interfaces``) is not inverted, and re-exported here so
code inside this package has one import site.

What this module *owns* is what appears in no interface signature:
``ChannelThread`` and ``ThreadState``. A thread is persistence, not
transport — an adapter never sees one, because an adapter has no memory
of a conversation (§4.2's "transport only"). It exists because §10 says
``channel_threads`` exists, and it is the manager's record, so it lives
with the manager.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from backend.core.interfaces import (
    ChannelCapability,
    ChannelErrorCode,
    ChannelMessage,
    ChannelName,
    HealthReport,
    IChannelAdapter,
    ICredentialResolver,
    InboundMessage,
    MessageDirection,
    SendReceipt,
    SendRequest,
)

__all__ = [
    "ChannelCapability",
    "ChannelErrorCode",
    "ChannelMessage",
    "ChannelName",
    "ChannelMessageRow",
    "ChannelThread",
    "HealthReport",
    "IChannelAdapter",
    "ICredentialResolver",
    "InboundMessage",
    "MessageDirection",
    "SendReceipt",
    "ReceivedMessage",
    "SendRequest",
    "ThreadState",
]


class ThreadState(StrEnum):
    """``channel_threads.state`` (§10).

    §10 names the column and never enumerates its values. These are the
    states the channel layer can actually distinguish today: a thread is
    open, or the owner has muted it. The autonomy-bearing states
    (shadowed, escalated, handed off) belong to the phases that can
    produce them — the same reason the autonomy columns are not on
    ``channel_messages`` yet.
    """

    OPEN = "open"
    MUTED = "muted"
    """No outbound may be sent. Nothing sets this in this phase; it is
    here because the send path checks it, and a mute that the schema
    cannot represent is not a mute."""


@dataclass(frozen=True, slots=True)
class ChannelThread:
    """One conversation with one peer on one channel (``channel_threads``).

    Identified externally by ``(channel, external_thread_id)`` — the pair
    §10 makes unique — and internally by ``id``, because
    ``channel_messages`` needs a stable foreign key that survives a peer
    changing handles.
    """

    id: str
    zone_id: str
    channel: ChannelName
    external_thread_id: str
    peer_id: str
    state: ThreadState
    created_at: datetime
    updated_at: datetime
    peer_display_name: str | None = None
    peer_tier: str | None = None
    last_inbound_at: datetime | None = None
    last_outbound_at: datetime | None = None
    memory_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ReceivedMessage:
    """What ``ChannelManager.receive`` gives back.

    Carries ``is_duplicate`` rather than returning an error on a
    redelivery, because a redelivery is a success: the vendor did its job
    and the message is safely recorded. The caller needs to know only so
    it can decline to act twice — which is the difference between
    idempotent and inert.
    """

    inbound: InboundMessage
    thread: ChannelThread
    is_duplicate: bool
    correlation_id: str
    """Derived deterministically from the message
    (``{channel}:{external_message_id}``), not generated. Determinism is
    what makes §13's chain hold: the channel event, the board task and
    every later event about that message all carry this value without
    anyone threading a generated id between two managers that do not know
    each other. A redelivery correlates to the same chain rather than
    starting a second one."""


@dataclass(frozen=True, slots=True)
class ChannelMessageRow:
    """A stored message with its persistence-side fields.

    Distinct from ``ChannelMessage``, which is the transport DTO an
    adapter also produces from a vendor response and therefore cannot
    carry an internal id, a thread key or a recall deadline. Keeping them
    apart is what stops "the message we stored" and "the message the
    vendor described" from drifting into one loosely-typed shape.
    """

    id: str
    thread_id: str
    channel: ChannelName
    direction: MessageDirection
    external_message_id: str | None
    body: str
    correlation_id: str
    created_at: datetime
    recallable_until: datetime | None = None
    recalled_at: datetime | None = None

    def is_recallable(self, now: datetime) -> bool:
        """Whether §7.3 point 3's window is still open for this message.

        Three states collapse to False here and they are not the same:
        never autonomous (no deadline), window closed (deadline passed),
        already withdrawn (``recalled_at`` set). Callers that need to
        tell the owner *why* check the fields; callers that only need to
        know whether to call the vendor use this.
        """
        return (
            self.recalled_at is None
            and self.recallable_until is not None
            and now < self.recallable_until
        )
