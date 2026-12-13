"""Data access for ``channel_messages`` (COWORK_ZONE.md §10).

This module owns the two idempotency mechanisms §3.2 requires, and they
are not the same mechanism pointed in two directions:

**Inbound** collapses on the vendor's ``external_message_id``. A
redelivered update finds the existing row and is dropped. The task board
deduplicates too (§5.2), so this is the second of two independent gates —
which is the point: the board protects against duplicate *work*, this
protects against duplicate *history*.

**Outbound** reserves ``idempotency_key`` before the vendor is called and
confirms afterwards. The ordering is what makes it correct under
concurrency: two coroutines sending the same reply cannot both find no
row and both call Telegram, because the first insert wins the unique
index and the second sees the reservation. A check-then-send would race
in exactly the window that produces a double-post — the failure §5.1
exists to prevent.

A reservation whose send then fails is released, so a retry can take the
key again. Leaving it would turn one transient network error into a
permanently unsendable message.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from backend.core.interfaces import ChannelMessage, ChannelName, MessageDirection
from backend.managers.channels.models import ChannelMessageRow
from backend.managers.channels.repositories._mapping import (
    dump_json,
    iso,
    now,
    to_message,
    to_message_row,
)
from backend.managers.database import DatabaseManager

_COLUMNS = (
    "id, thread_id, channel, direction, external_message_id, body, media_json, "
    "idempotency_key, correlation_id, created_at, recallable_until, recalled_at"
)


class MessageRepository:
    """Reads and writes message rows."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    async def record_inbound(
        self,
        *,
        thread_id: str,
        external_thread_id: str,
        channel: ChannelName,
        external_message_id: str,
        body: str,
        correlation_id: str,
        media: Mapping[str, Any] | None = None,
    ) -> tuple[ChannelMessage, bool]:
        """Store an inbound message, or return the existing one.

        Returns ``(message, created)``. ``created`` is False on a
        redelivery. Lookup and insert share a transaction for the same
        reason the board's does: two deliveries of one update must not
        both find nothing.
        """
        async with self._db.transaction() as tx:
            existing = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM channel_messages "
                "WHERE channel = ? AND external_message_id = ?",
                (channel, external_message_id),
            )
            if existing is not None:
                return to_message(existing, external_thread_id=external_thread_id), False

            message_id = str(uuid.uuid4())
            await tx.execute(
                "INSERT INTO channel_messages "
                "(id, thread_id, channel, direction, external_message_id, body, "
                " media_json, idempotency_key, correlation_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    message_id,
                    thread_id,
                    channel,
                    MessageDirection.INBOUND,
                    external_message_id,
                    body,
                    dump_json(media),
                    correlation_id,
                    iso(now()),
                ),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM channel_messages WHERE id = ?", (message_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("message insert did not persist")
            return to_message(row, external_thread_id=external_thread_id), True

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def reserve_outbound(
        self,
        *,
        thread_id: str,
        external_thread_id: str,
        channel: ChannelName,
        body: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> tuple[str | None, ChannelMessage | None]:
        """Claim ``idempotency_key`` for a send that has not happened yet.

        Returns ``(message_id, None)`` when the key is newly claimed and
        the caller should now call the vendor, or ``(None, existing)``
        when the key was already used and the caller must not send again.

        The reserved row is real history with a NULL
        ``external_message_id`` until ``confirm`` writes one. That NULL is
        the marker for "we intended to send this"; a crash between
        reservation and confirmation leaves it visible rather than losing
        the fact that a send was attempted.
        """
        async with self._db.transaction() as tx:
            existing = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM channel_messages WHERE idempotency_key = ?",
                (idempotency_key,),
            )
            if existing is not None:
                return None, to_message(existing, external_thread_id=external_thread_id)

            message_id = str(uuid.uuid4())
            await tx.execute(
                "INSERT INTO channel_messages "
                "(id, thread_id, channel, direction, external_message_id, body, "
                " media_json, idempotency_key, correlation_id, created_at) "
                "VALUES (?, ?, ?, ?, NULL, ?, '{}', ?, ?, ?)",
                (
                    message_id,
                    thread_id,
                    channel,
                    MessageDirection.OUTBOUND,
                    body,
                    idempotency_key,
                    correlation_id,
                    iso(now()),
                ),
            )
            return message_id, None

    async def confirm_outbound(
        self,
        message_id: str,
        external_message_id: str,
        *,
        recallable_until: datetime | None = None,
    ) -> None:
        """Write the id the vendor assigned onto a reserved row.

        ``recallable_until`` is set only for an autonomous send (§7.3
        point 3). A NULL deadline means the message was never recallable,
        which is a different state from a window that has closed — the
        recall path needs to tell the owner "that was not sent
        autonomously" apart from "you are too late".
        """
        await self._db.execute(
            "UPDATE channel_messages SET external_message_id = ?, recallable_until = ? "
            "WHERE id = ?",
            (external_message_id, iso(recallable_until), message_id),
        )

    async def get_by_external_id(
        self, channel: ChannelName, external_message_id: str
    ) -> ChannelMessageRow | None:
        """One stored message, with its recall state.

        Returns the row shape rather than ``ChannelMessage`` because the
        recall path needs the internal id, the thread and the deadline —
        none of which belong on the transport DTO an adapter also
        produces.
        """
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM channel_messages "
            "WHERE channel = ? AND external_message_id = ?",
            (channel, external_message_id),
        )
        return None if row is None else to_message_row(row)

    async def list_recallable(
        self, channel: ChannelName, *, now: datetime, limit: int = 20
    ) -> tuple[ChannelMessageRow, ...]:
        """Messages still inside their recall window, newest first.

        Ordered newest first because that is the order the owner means:
        ``/undo`` with no argument is "the thing I just watched go out".
        """
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM channel_messages "
            "WHERE channel = ? AND recalled_at IS NULL "
            "  AND recallable_until IS NOT NULL AND recallable_until > ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (channel, iso(now), limit),
        )
        return tuple(to_message_row(row) for row in rows)

    async def mark_recalled(self, message_id: str, *, at: datetime) -> bool:
        """Record that a message was withdrawn. False if it already was.

        Compare-and-set on ``recalled_at IS NULL``, for the same reason
        an approval decision is: two ``/undo`` commands must produce one
        withdrawal, and the second needs to learn it lost rather than
        calling the vendor again.
        """
        async with self._db.transaction() as tx:
            current = await tx.fetch_one(
                "SELECT recalled_at FROM channel_messages WHERE id = ?", (message_id,)
            )
            if current is None or current["recalled_at"] is not None:
                return False
            await tx.execute(
                "UPDATE channel_messages SET recalled_at = ? WHERE id = ?",
                (iso(at), message_id),
            )
            return True

    async def release_reservation(self, message_id: str) -> None:
        """Drop a reservation whose send failed, freeing its key for a retry.

        Deletion rather than a tombstone column: the row records that a
        message exists, and no message does. Keeping it would show a sent
        message in the thread history that the peer never received.
        """
        await self._db.execute("DELETE FROM channel_messages WHERE id = ?", (message_id,))

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def count_outbound_since(
        self, *, channel: ChannelName, peer_id: str, since: datetime
    ) -> int:
        """How many messages went to this peer since ``since``.

        Counted over ``channel_threads`` rather than one thread id: a
        quota is per *peer* (§7.3 point 5), and the same person can hold
        more than one thread on a channel — a direct chat and a group.
        Counting one thread would let a burst split across two evade the
        cap entirely.
        """
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS n FROM channel_messages m "
            "JOIN channel_threads t ON t.id = m.thread_id "
            "WHERE m.channel = ? AND t.peer_id = ? AND m.direction = ? "
            "  AND m.created_at >= ?",
            (channel, peer_id, MessageDirection.OUTBOUND, iso(since)),
        )
        return 0 if row is None else int(row["n"])

    async def count_outbound_in_zone_since(self, *, zone_id: str, since: datetime) -> int:
        """How many messages the whole zone has sent since ``since``.

        §7.3 point 5 caps three things — per peer per hour, per zone per
        hour, per day — and only the first is a per-peer question. A zone
        that answers ten people twice each has sent twenty messages, and
        a per-peer cap sees two.
        """
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS n FROM channel_messages m "
            "JOIN channel_threads t ON t.id = m.thread_id "
            "WHERE t.zone_id = ? AND m.direction = ? AND m.created_at >= ?",
            (zone_id, MessageDirection.OUTBOUND, iso(since)),
        )
        return 0 if row is None else int(row["n"])

    async def recent_outbound_bodies(
        self, *, thread_id: str, since: datetime, limit: int = 25
    ) -> tuple[str, ...]:
        """Bodies of recent outbound messages in one thread.

        Thread-scoped, unlike the quota count: repeating yourself is only
        repetition within one conversation. The same sentence sent to two
        different people is not a duplicate, it is a reply.
        """
        rows = await self._db.fetch_all(
            "SELECT body FROM channel_messages "
            "WHERE thread_id = ? AND direction = ? AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT ?",
            (thread_id, MessageDirection.OUTBOUND, iso(since), limit),
        )
        return tuple(str(row["body"]) for row in rows)

    async def list_thread(
        self, thread_id: str, *, external_thread_id: str, limit: int = 50
    ) -> tuple[ChannelMessage, ...]:
        """Recent messages in a thread, oldest first.

        Newest ``limit`` rows, then reversed: a conversation reads
        forwards, but "the last 50" is what the caller means.
        """
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM channel_messages WHERE thread_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (thread_id, limit),
        )
        return tuple(
            to_message(row, external_thread_id=external_thread_id) for row in reversed(rows)
        )
