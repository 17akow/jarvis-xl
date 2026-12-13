"""Data access for ``approval_requests`` — pending decisions (§10, §7.1).

One table for two levels. §7.1's L1 ("drafts a reply, delivers it to the
owner. Nothing sent automatically") and L2 ("sends only after explicit
approval") are the same pending-decision mechanism; only the policy
verdict that produced the row differs, and the row records which. Two
tables would have been two names for one thing.

**The pending state is a row, never memory.** A draft the owner has not
answered must survive a restart — the process may be restarted between a
message arriving in the evening and the owner reading it in the morning,
and a pending decision that evaporated would silently drop the reply.
This is also why the existing ``backend/api/approval.py`` is not reused:
that primitive blocks on a WebSocket answer with a timeout, which is
right for a live chat turn and wrong for a decision measured in hours.

**Deciding is a compare-and-set.** Two ``/send`` commands for one draft —
a double tap, a retried message — must produce one send. The update
carries ``decision IS NULL`` in its WHERE clause, so the second one
changes no rows and the caller learns it lost.
"""

from __future__ import annotations

import secrets as _secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend.managers.cowork.repositories._mapping import iso, now, parse_dt, require_dt
from backend.managers.database import DatabaseManager

SHORT_ID_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
"""No 0/O, no 1/I/L. The owner reads this off a phone screen and types it
back into a chat; the pairs that get mistyped are worth removing rather
than explaining."""

SHORT_ID_LENGTH = 6
_SHORT_ID_ATTEMPTS = 8


class ApprovalDecision:
    """What the owner did with a draft.

    ``SENT`` covers both "sent as written" and "sent after editing" —
    the distinction lives in ``sent_text``, which is what shadow-mode
    agreement is measured against. Collapsing them into one decision and
    keeping the text is what makes an edit measurable rather than a
    second decision type nobody would remember to add.
    """

    SENT = "sent"
    DROPPED = "dropped"


class ApprovalSubject:
    DRAFT = "draft"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """One pending or decided draft."""

    id: str
    zone_id: str
    short_id: str
    subject_type: str
    subject_id: str
    autonomy_level: str
    draft_text: str
    correlation_id: str
    requested_at: datetime
    thread_id: str | None = None
    decided_at: datetime | None = None
    decision: str | None = None
    decided_by: str | None = None
    sent_text: str | None = None
    channel_message_id: str | None = None
    card_message_id: str | None = None
    """The message the draft card was delivered as, when it was.

    What a button tap and a reply-to-edit are matched against.
    ``None`` when delivery failed, and then the typed path is the
    only way to decide the draft."""

    @property
    def is_pending(self) -> bool:
        return self.decision is None

    @property
    def was_edited(self) -> bool:
        """Whether the owner changed the draft before sending it.

        The signal shadow mode actually measures: a verbatim send is
        agreement, an edited send is partial, a drop is disagreement.
        """
        return (
            self.decision == ApprovalDecision.SENT
            and self.sent_text is not None
            and self.sent_text.strip() != self.draft_text.strip()
        )


_COLUMNS = (
    "id, zone_id, short_id, subject_type, subject_id, autonomy_level, draft_text, "
    "thread_id, correlation_id, requested_at, decided_at, decision, decided_by, "
    "sent_text, channel_message_id, card_message_id"
)


def _to_request(row: Mapping[str, Any]) -> ApprovalRequest:
    def optional(key: str) -> str | None:
        return None if row[key] is None else str(row[key])

    return ApprovalRequest(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        short_id=str(row["short_id"]),
        subject_type=str(row["subject_type"]),
        subject_id=str(row["subject_id"]),
        autonomy_level=str(row["autonomy_level"]),
        draft_text=str(row["draft_text"]),
        thread_id=optional("thread_id"),
        correlation_id=str(row["correlation_id"]),
        requested_at=require_dt(row["requested_at"]),
        decided_at=parse_dt(row["decided_at"]),
        decision=optional("decision"),
        decided_by=optional("decided_by"),
        sent_text=optional("sent_text"),
        channel_message_id=optional("channel_message_id"),
        card_message_id=optional("card_message_id"),
    )


class ApprovalRepository:
    """Reads and writes pending decisions."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def create(
        self,
        *,
        zone_id: str,
        subject_id: str,
        autonomy_level: str,
        draft_text: str,
        correlation_id: str,
        thread_id: str | None = None,
        subject_type: str = ApprovalSubject.DRAFT,
    ) -> ApprovalRequest:
        """Record a draft awaiting the owner's decision."""
        async with self._db.transaction() as tx:
            for _ in range(_SHORT_ID_ATTEMPTS):
                short_id = "".join(
                    _secrets.choice(SHORT_ID_ALPHABET) for _ in range(SHORT_ID_LENGTH)
                )
                clash = await tx.fetch_one(
                    "SELECT 1 AS hit FROM approval_requests WHERE zone_id = ? AND short_id = ?",
                    (zone_id, short_id),
                )
                if clash is None:
                    break
            else:  # pragma: no cover - 31^6 space, eight draws
                raise RuntimeError("could not allocate a unique short id")

            request_id = str(uuid.uuid4())
            await tx.execute(
                "INSERT INTO approval_requests "
                "(id, zone_id, short_id, subject_type, subject_id, autonomy_level, "
                " draft_text, thread_id, correlation_id, requested_at, decided_at, "
                " decision, decided_by, sent_text, channel_message_id, "
                " card_message_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, NULL)",
                (
                    request_id,
                    zone_id,
                    short_id,
                    subject_type,
                    subject_id,
                    autonomy_level,
                    draft_text,
                    thread_id,
                    correlation_id,
                    iso(now()),
                ),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM approval_requests WHERE id = ?", (request_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("approval insert did not persist")
            return _to_request(row)

    async def attach_card(self, request_id: str, card_message_id: str) -> None:
        """Record which message the card was delivered as.

        Written after delivery rather than at creation, because the id
        does not exist until the vendor has accepted the send — and a
        draft whose delivery failed must keep a NULL here so the tap and
        reply paths do not match a card nobody can see.
        """
        await self._db.execute(
            "UPDATE approval_requests SET card_message_id = ? WHERE id = ?",
            (card_message_id, request_id),
        )

    async def get_by_card(self, zone_id: str, card_message_id: str) -> ApprovalRequest | None:
        """The pending draft a tap or a reply refers to.

        Scoped to undecided rows: a card whose draft was already settled
        is still on the owner's screen and still tappable, and matching
        it would resurrect a closed decision rather than reporting it.
        """
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM approval_requests "
            "WHERE zone_id = ? AND card_message_id = ? AND decision IS NULL",
            (zone_id, card_message_id),
        )
        return None if row is None else _to_request(row)

    async def get_by_short_id(self, zone_id: str, short_id: str) -> ApprovalRequest | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM approval_requests WHERE zone_id = ? AND short_id = ?",
            (zone_id, short_id.strip().upper()),
        )
        return None if row is None else _to_request(row)

    async def list_pending(self, zone_id: str, *, limit: int = 50) -> tuple[ApprovalRequest, ...]:
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM approval_requests "
            "WHERE zone_id = ? AND decision IS NULL ORDER BY requested_at ASC LIMIT ?",
            (zone_id, limit),
        )
        return tuple(_to_request(row) for row in rows)

    async def list_decided(
        self, zone_id: str, *, since: datetime | None = None, limit: int = 500
    ) -> tuple[ApprovalRequest, ...]:
        """Decided rows, oldest first — the shadow evaluator's input."""
        if since is None:
            rows = await self._db.fetch_all(
                f"SELECT {_COLUMNS} FROM approval_requests "
                "WHERE zone_id = ? AND decision IS NOT NULL "
                "ORDER BY decided_at ASC LIMIT ?",
                (zone_id, limit),
            )
        else:
            rows = await self._db.fetch_all(
                f"SELECT {_COLUMNS} FROM approval_requests "
                "WHERE zone_id = ? AND decision IS NOT NULL AND decided_at >= ? "
                "ORDER BY decided_at ASC LIMIT ?",
                (zone_id, iso(since), limit),
            )
        return tuple(_to_request(row) for row in rows)

    async def decide(
        self,
        request_id: str,
        *,
        decision: str,
        decided_by: str,
        sent_text: str | None = None,
        channel_message_id: str | None = None,
    ) -> ApprovalRequest | None:
        """Settle a pending request. Returns ``None`` if it was already settled.

        Compare-and-set on ``decision IS NULL``: a double tap or a
        retried command must produce one send, and the loser needs to
        know it lost rather than sending a second message.
        """
        async with self._db.transaction() as tx:
            # Look, then write, inside one transaction — which holds the
            # Database Manager's lock for the whole block, so no other
            # coroutine can settle the row in between.
            #
            # Not an UPDATE ... WHERE decision IS NULL followed by a
            # re-read: that cannot distinguish "I settled it" from "an
            # identical earlier command settled it", and the identical
            # earlier command is the case that matters — a double-tapped
            # /send would read its own prior decision back and send twice.
            current = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM approval_requests WHERE id = ?", (request_id,)
            )
            if current is None or current["decision"] is not None:
                return None

            await tx.execute(
                "UPDATE approval_requests SET decision = ?, decided_by = ?, "
                "decided_at = ?, sent_text = ?, channel_message_id = ? "
                "WHERE id = ?",
                (
                    decision,
                    decided_by,
                    iso(now()),
                    sent_text,
                    channel_message_id,
                    request_id,
                ),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM approval_requests WHERE id = ?", (request_id,)
            )
            if row is None:  # pragma: no cover - just updated
                return None
            return _to_request(row)
