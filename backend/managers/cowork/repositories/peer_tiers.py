"""Data access for ``peer_tiers`` (COWORK_ZONE.md §10, §7.3 point 1).

**Nothing here auto-creates a row.** §7.3 point 1 says "L3 requires an
explicit ``peer_tier = A`` row. There is no default to autonomous", and
that is only true if the absence of a row stays absent. A lookup that
quietly inserted an ``unknown`` row on first contact would be harmless
today and would be exactly the thing a later convenience change grows
from. ``get`` returns ``None`` and the policy decides what ``None``
means.

``seed`` is the one insert path, called at startup from configuration.
It never overwrites: the tier is the owner's to grant, and
``agreement_rate`` / ``sample_size`` / ``shadow_until`` are the
evaluator's to measure. A restart must not reset a peer's measured
history, or shadow mode would never finish.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from backend.core.interfaces import PeerTier
from backend.managers.cowork.models import PeerTierRecord
from backend.managers.cowork.repositories._mapping import iso, now, parse_dt, require_dt
from backend.managers.database import DatabaseManager

_COLUMNS = (
    "id, zone_id, channel, peer_id, tier, shadow_until, agreement_rate, "
    "sample_size, notes, created_at, updated_at"
)


def _to_record(row: Mapping[str, Any]) -> PeerTierRecord:
    return PeerTierRecord(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        channel=str(row["channel"]),
        peer_id=str(row["peer_id"]),
        tier=PeerTier(row["tier"]),
        shadow_until=parse_dt(row["shadow_until"]),
        agreement_rate=None if row["agreement_rate"] is None else float(row["agreement_rate"]),
        sample_size=int(row["sample_size"]),
        notes=None if row["notes"] is None else str(row["notes"]),
        created_at=require_dt(row["created_at"]),
        updated_at=require_dt(row["updated_at"]),
    )


class PeerTierRepository:
    """Reads and writes peer tier rows."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get(self, zone_id: str, channel: str, peer_id: str) -> PeerTierRecord | None:
        """The peer's row, or ``None`` if the owner has never granted one."""
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM peer_tiers "
            "WHERE zone_id = ? AND channel = ? AND peer_id = ?",
            (zone_id, channel, peer_id),
        )
        return None if row is None else _to_record(row)

    async def list_for_zone(self, zone_id: str) -> tuple[PeerTierRecord, ...]:
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM peer_tiers WHERE zone_id = ? ORDER BY peer_id",
            (zone_id,),
        )
        return tuple(_to_record(row) for row in rows)

    async def seed(
        self,
        *,
        zone_id: str,
        channel: str,
        peer_id: str,
        tier: PeerTier,
        notes: str | None = None,
    ) -> PeerTierRecord:
        """Insert this peer's row if it has none; otherwise leave it alone.

        Returns the row either way. Lookup and insert share a transaction
        so a concurrent seed of the same peer cannot double-insert; the
        UNIQUE constraint is the schema-level backstop.
        """
        async with self._db.transaction() as tx:
            existing = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM peer_tiers "
                "WHERE zone_id = ? AND channel = ? AND peer_id = ?",
                (zone_id, channel, peer_id),
            )
            if existing is not None:
                return _to_record(existing)

            stamp = now()
            record_id = str(uuid.uuid4())
            await tx.execute(
                "INSERT INTO peer_tiers "
                "(id, zone_id, channel, peer_id, tier, shadow_until, agreement_rate, "
                " sample_size, notes, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?)",
                (record_id, zone_id, channel, peer_id, tier, notes, iso(stamp), iso(stamp)),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM peer_tiers WHERE id = ?", (record_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("peer tier insert did not persist")
            return _to_record(row)

    async def start_shadow(self, record_id: str, until: datetime) -> None:
        """Set the shadow deadline, once. Re-calling does not extend it.

        Idempotence matters here: a restart re-enters the same code path,
        and a deadline that moved forward on every start would make the
        shadow period unfinishable.
        """
        await self._db.execute(
            "UPDATE peer_tiers SET shadow_until = ?, updated_at = ? "
            "WHERE id = ? AND shadow_until IS NULL",
            (iso(until), iso(now()), record_id),
        )

    async def record_measurement(
        self, record_id: str, *, agreement_rate: float, sample_size: int
    ) -> None:
        """Write what the shadow evaluator measured.

        Separate from ``seed`` and from tier changes on purpose: this is
        the only path that writes measured state, so "who moved this
        number" has one answer.
        """
        await self._db.execute(
            "UPDATE peer_tiers SET agreement_rate = ?, sample_size = ?, updated_at = ? "
            "WHERE id = ?",
            (agreement_rate, sample_size, iso(now()), record_id),
        )

    async def set_tier(self, record_id: str, tier: PeerTier) -> None:
        """Change a granted tier. Used by promotion and by demotion."""
        await self._db.execute(
            "UPDATE peer_tiers SET tier = ?, updated_at = ? WHERE id = ?",
            (tier, iso(now()), record_id),
        )
