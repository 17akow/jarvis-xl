"""Row <-> DTO mapping for the channel repositories.

Deliberately a sibling of ``backend/managers/cowork/repositories/
_mapping.py`` rather than an import of it. The two share encoding
*conventions* — ISO-8601 UTC text for timestamps, JSON in TEXT for
structured columns — because both are constrained by the same engine, not
because either owns the other. Importing across manager packages to save
four small functions would couple the channel layer's storage to the
cowork layer's, so that a change to how the board stores a timestamp
would silently change how a message stores one.

The conventions themselves are documented once, in the cowork module and
in DATABASE.md; this file applies them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from backend.core.interfaces import (
    ChannelMessage,
    ChannelName,
    MessageDirection,
)
from backend.managers.channels.models import ChannelMessageRow, ChannelThread, ThreadState


def now() -> datetime:
    """Current time, always timezone-aware UTC."""
    return datetime.now(UTC)


def iso(value: datetime | None) -> str | None:
    """Encode a datetime for storage; ``None`` passes through."""
    return None if value is None else value.astimezone(UTC).isoformat()


def parse_dt(value: Any) -> datetime | None:
    """Decode a stored timestamp, normalizing to aware UTC."""
    if value is None:
        return None
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def require_dt(value: Any) -> datetime:
    """Decode a NOT NULL timestamp column."""
    parsed = parse_dt(value)
    if parsed is None:
        raise ValueError("expected a timestamp, found NULL")
    return parsed


def dump_json(value: Mapping[str, Any] | None) -> str:
    """Encode a JSON column. ``None`` becomes an empty object."""
    return json.dumps(dict(value) if value else {})


def load_json(value: Any) -> dict[str, Any]:
    """Decode a JSON object column, tolerating NULL."""
    if value in (None, ""):
        return {}
    loaded = json.loads(str(value))
    return dict(loaded) if isinstance(loaded, dict) else {}


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)


def to_thread(row: Mapping[str, Any]) -> ChannelThread:
    return ChannelThread(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        channel=ChannelName(row["channel"]),
        external_thread_id=str(row["external_thread_id"]),
        peer_id=str(row["peer_id"]),
        state=ThreadState(row["state"]),
        created_at=require_dt(row["created_at"]),
        updated_at=require_dt(row["updated_at"]),
        peer_display_name=_optional_str(row["peer_display_name"]),
        peer_tier=_optional_str(row["peer_tier"]),
        last_inbound_at=parse_dt(row["last_inbound_at"]),
        last_outbound_at=parse_dt(row["last_outbound_at"]),
        memory_ref=_optional_str(row["memory_ref"]),
    )


def to_message(row: Mapping[str, Any], *, external_thread_id: str) -> ChannelMessage:
    """Build the transport-shaped DTO from a stored row.

    ``external_thread_id`` is passed in rather than read from the row:
    ``channel_messages`` stores the internal ``thread_id`` foreign key,
    while ``ChannelMessage`` — which an adapter also produces from a
    vendor response — speaks the vendor's thread id. The caller has just
    resolved the thread, so it holds the value; joining for it on every
    row would cost a join to restate something already known.
    """
    return ChannelMessage(
        channel=ChannelName(row["channel"]),
        external_thread_id=external_thread_id,
        external_message_id=str(row["external_message_id"] or ""),
        direction=MessageDirection(row["direction"]),
        text=str(row["body"]),
        created_at=require_dt(row["created_at"]),
    )


def to_message_row(row: Mapping[str, Any]) -> ChannelMessageRow:
    """Build the persistence-side DTO, recall state included."""
    return ChannelMessageRow(
        id=str(row["id"]),
        thread_id=str(row["thread_id"]),
        channel=ChannelName(row["channel"]),
        direction=MessageDirection(row["direction"]),
        external_message_id=_optional_str(row["external_message_id"]),
        body=str(row["body"]),
        correlation_id=str(row["correlation_id"]),
        created_at=require_dt(row["created_at"]),
        recallable_until=parse_dt(row["recallable_until"]),
        recalled_at=parse_dt(row["recalled_at"]),
    )
