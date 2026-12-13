"""Data access for ``channel_threads`` (COWORK_ZONE.md §10).

Manager-owned, like every repository in this codebase: nothing outside
``backend/managers/channels/`` reads or writes these rows
(PROJECT_RULES §13). SQL and atomicity live here; the rules about what a
thread *means* live in ``channel_manager.py``.

Portable SQL only — no ``RETURNING``, no ``ON CONFLICT``, no driver
import. Moving to PostgreSQL replaces the Database Manager, not this
file.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from backend.core.interfaces import ChannelName
from backend.managers.channels.models import ChannelThread, ThreadState
from backend.managers.channels.repositories._mapping import iso, now, to_thread
from backend.managers.database import DatabaseManager

_COLUMNS = (
    "id, zone_id, channel, external_thread_id, peer_id, peer_display_name, "
    "peer_tier, state, last_inbound_at, last_outbound_at, memory_ref, "
    "created_at, updated_at"
)


class ThreadRepository:
    """Reads and writes conversation rows."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get(self, channel: ChannelName, external_thread_id: str) -> ChannelThread | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM channel_threads "
            "WHERE channel = ? AND external_thread_id = ?",
            (channel, external_thread_id),
        )
        return None if row is None else to_thread(row)

    async def get_by_id(self, thread_id: str) -> ChannelThread | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM channel_threads WHERE id = ?", (thread_id,)
        )
        return None if row is None else to_thread(row)

    async def list_threads(self, zone_id: str, *, limit: int = 100) -> tuple[ChannelThread, ...]:
        """Most recently active first — what the UI lane renders."""
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM channel_threads WHERE zone_id = ? "
            "ORDER BY updated_at DESC LIMIT ?",
            (zone_id, limit),
        )
        return tuple(to_thread(row) for row in rows)

    async def ensure(
        self,
        *,
        zone_id: str,
        channel: ChannelName,
        external_thread_id: str,
        peer_id: str,
        peer_display_name: str | None = None,
    ) -> ChannelThread:
        """Return the thread for this peer, creating it on first contact.

        Lookup and insert share one transaction, so two messages arriving
        from the same new peer at once cannot both find nothing and both
        insert. ``UNIQUE(channel, external_thread_id)`` stays as the
        schema-level backstop for any path that ever bypasses this.

        An existing thread has its display name refreshed — people rename
        themselves, and a lane showing a two-year-old handle is a stale
        lane — but nothing else about it is touched here. State and
        activity timestamps are the manager's to move.
        """
        async with self._db.transaction() as tx:
            existing = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM channel_threads "
                "WHERE channel = ? AND external_thread_id = ?",
                (channel, external_thread_id),
            )
            if existing is not None:
                thread = to_thread(existing)
                if peer_display_name and peer_display_name != thread.peer_display_name:
                    await tx.execute(
                        "UPDATE channel_threads SET peer_display_name = ?, updated_at = ? "
                        "WHERE id = ?",
                        (peer_display_name, iso(now()), thread.id),
                    )
                    refreshed = await tx.fetch_one(
                        f"SELECT {_COLUMNS} FROM channel_threads WHERE id = ?", (thread.id,)
                    )
                    if refreshed is not None:
                        return to_thread(refreshed)
                return thread

            thread_id = str(uuid.uuid4())
            stamp = now()
            await tx.execute(
                "INSERT INTO channel_threads "
                "(id, zone_id, channel, external_thread_id, peer_id, peer_display_name, "
                " peer_tier, state, last_inbound_at, last_outbound_at, memory_ref, "
                " created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, NULL, ?, ?)",
                (
                    thread_id,
                    zone_id,
                    channel,
                    external_thread_id,
                    peer_id,
                    peer_display_name,
                    ThreadState.OPEN,
                    iso(stamp),
                    iso(stamp),
                ),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM channel_threads WHERE id = ?", (thread_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("thread insert did not persist")
            return to_thread(row)

    async def touch_inbound(self, thread_id: str, at: datetime) -> None:
        await self._db.execute(
            "UPDATE channel_threads SET last_inbound_at = ?, updated_at = ? WHERE id = ?",
            (iso(at), iso(now()), thread_id),
        )

    async def touch_outbound(self, thread_id: str, at: datetime) -> None:
        await self._db.execute(
            "UPDATE channel_threads SET last_outbound_at = ?, updated_at = ? WHERE id = ?",
            (iso(at), iso(now()), thread_id),
        )
