"""Row <-> DTO mapping shared by the cowork repositories.

Every repository in this package returns DTOs and accepts DTOs; a raw
row never escapes (COWORK_ZONE.md §21.1, PROJECT_RULES §13). This module
holds the conversions that would otherwise be duplicated across four
repositories.

**Timestamps.** Stored as ISO-8601 UTC text, matching every existing
table in ``migrations.py``. SQLite has no datetime type, so the encoding
is ours to choose and ours to apply consistently: ``iso()`` on the way
in, ``parse_dt()`` on the way out. Naive values read back from an older
row are assumed UTC rather than local — a naive timestamp compared
against an aware ``now`` raises, and silently treating stored UTC as
local time would shift every lease deadline by the machine's offset.

**Booleans.** INTEGER 0/1, as SQLite has no BOOLEAN.

**Lists.** ``capabilities`` / ``permission_scopes`` are declared as
arrays in §10; SQLite has no array type, so they are JSON arrays in
TEXT.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from backend.managers.cowork.models import (
    CoworkMember,
    CoworkTask,
    SurfaceLock,
    TaskPriority,
    TaskStatus,
    TaskType,
    ZoneRunState,
    ZoneState,
)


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
        # Stored by this codebase as UTC; attaching UTC rather than the
        # local zone keeps deadline arithmetic correct on any machine.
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


def load_json_or_none(value: Any) -> dict[str, Any] | None:
    """Decode a nullable JSON column, preserving the NULL.

    Distinct from ``load_json``: a task that has not finished must be
    distinguishable from one that finished with an empty result.
    """
    if value in (None, ""):
        return None
    return load_json(value)


def dump_list(values: Sequence[str]) -> str:
    """Encode a TEXT[] column as a JSON array."""
    return json.dumps(list(values))


def load_list(value: Any) -> tuple[str, ...]:
    """Decode a TEXT[] column."""
    if value in (None, ""):
        return ()
    loaded = json.loads(str(value))
    return tuple(str(item) for item in loaded) if isinstance(loaded, list) else ()


# ---------------------------------------------------------------------------
# Row -> DTO
# ---------------------------------------------------------------------------


def to_zone(row: Mapping[str, Any]) -> ZoneState:
    return ZoneState(
        id=str(row["id"]),
        name=str(row["name"]),
        status=ZoneRunState(row["status"]),
        created_at=require_dt(row["created_at"]),
        updated_at=require_dt(row["updated_at"]),
        kill_switch=bool(row["kill_switch"]),
        paused_reason=None if row["paused_reason"] is None else str(row["paused_reason"]),
    )


def to_task(row: Mapping[str, Any]) -> CoworkTask:
    return CoworkTask(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        task_type=TaskType(row["type"]),
        status=TaskStatus(row["status"]),
        priority=TaskPriority(int(row["priority"])),
        payload=load_json(row["payload_json"]),
        correlation_id=str(row["correlation_id"]),
        created_at=require_dt(row["created_at"]),
        updated_at=require_dt(row["updated_at"]),
        dedupe_key=None if row["dedupe_key"] is None else str(row["dedupe_key"]),
        lease_owner=None if row["lease_owner"] is None else str(row["lease_owner"]),
        lease_expires_at=parse_dt(row["lease_expires_at"]),
        available_at=parse_dt(row["available_at"]),
        attempt_count=int(row["attempt_count"]),
        max_attempts=int(row["max_attempts"]),
        result=load_json_or_none(row["result_json"]),
        error=load_json_or_none(row["error_json"]),
    )


def to_member(row: Mapping[str, Any]) -> CoworkMember:
    return CoworkMember(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        agent_name=str(row["agent_name"]),
        capabilities=load_list(row["capabilities"]),
        permission_scopes=load_list(row["permission_scopes"]),
        enabled=bool(row["enabled"]),
    )


def to_lock(row: Mapping[str, Any]) -> SurfaceLock:
    return SurfaceLock(
        surface_key=str(row["surface_key"]),
        zone_id=str(row["zone_id"]),
        holder_agent=str(row["holder_agent"]),
        acquired_at=require_dt(row["acquired_at"]),
        expires_at=require_dt(row["expires_at"]),
    )
