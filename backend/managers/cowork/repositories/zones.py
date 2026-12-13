"""Data access for ``cowork_zones`` and ``cowork_members``.

Manager-owned: nothing outside ``backend/managers/cowork/`` touches
these tables (COWORK_ZONE.md §3.1 "no direct DB access outside its
repositories", PROJECT_RULES §13). Every method goes through the
Database Manager's query API — this package never imports a database
driver, which ``tests/unit/test_database_boundary.py`` enforces at the
import level.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from backend.managers.cowork.models import CoworkMember, ZoneRunState, ZoneState
from backend.managers.cowork.repositories._mapping import (
    dump_list,
    iso,
    now,
    to_member,
    to_zone,
)
from backend.managers.database import DatabaseManager

_ZONE_COLUMNS = (
    "id, name, status, kill_switch, paused_reason, quota_json, created_at, updated_at"
)
_MEMBER_COLUMNS = (
    "id, zone_id, agent_name, capabilities, permission_scopes, enabled, created_at"
)


class ZoneRepository:
    """Reads and writes zone rows and their membership."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Zones
    # ------------------------------------------------------------------

    async def get_by_name(self, name: str) -> ZoneState | None:
        row = await self._db.fetch_one(
            f"SELECT {_ZONE_COLUMNS} FROM cowork_zones WHERE name = ?", (name,)
        )
        return None if row is None else to_zone(row)

    async def get(self, zone_id: str) -> ZoneState | None:
        row = await self._db.fetch_one(
            f"SELECT {_ZONE_COLUMNS} FROM cowork_zones WHERE id = ?", (zone_id,)
        )
        return None if row is None else to_zone(row)

    async def ensure(self, name: str) -> ZoneState:
        """Return the zone named ``name``, creating it if absent.

        Atomic read-then-write: a zone is created exactly once even if
        two callers race ``initialize()``. This is what makes
        ``ICoworkZone.initialize()`` idempotent, and therefore what makes
        a restart restore the previous zone rather than resetting it —
        §18's "board survives restart" depends on the zone row surviving
        too, kill switch and pause reason included.
        """
        async with self._db.transaction() as tx:
            existing = await tx.fetch_one(
                f"SELECT {_ZONE_COLUMNS} FROM cowork_zones WHERE name = ?", (name,)
            )
            if existing is not None:
                return to_zone(existing)
            stamp = now()
            zone_id = str(uuid.uuid4())
            await tx.execute(
                "INSERT INTO cowork_zones "
                "(id, name, status, kill_switch, paused_reason, quota_json, "
                " created_at, updated_at) "
                "VALUES (?, ?, ?, 0, NULL, '{}', ?, ?)",
                (zone_id, name, ZoneRunState.INITIALIZED, iso(stamp), iso(stamp)),
            )
            created = await tx.fetch_one(
                f"SELECT {_ZONE_COLUMNS} FROM cowork_zones WHERE id = ?", (zone_id,)
            )
            if created is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("zone insert did not persist")
            return to_zone(created)

    async def set_status(
        self, zone_id: str, status: ZoneRunState, *, paused_reason: str | None = None
    ) -> ZoneState | None:
        """Move a zone to ``status``, recording why if it is being paused.

        ``paused_reason`` is cleared on any non-paused status, so a
        resumed zone does not keep explaining a pause that ended.
        """
        reason = paused_reason if status is ZoneRunState.PAUSED else None
        await self._db.execute(
            "UPDATE cowork_zones SET status = ?, paused_reason = ?, updated_at = ? "
            "WHERE id = ?",
            (status, reason, iso(now()), zone_id),
        )
        return await self.get(zone_id)

    async def engage_kill_switch(self, zone_id: str) -> ZoneState | None:
        """Set the kill switch and move the zone to ``killed``.

        Both, in one statement, because they must never disagree: a zone
        whose status said ``killed`` but whose switch was clear would
        resume on the next restart, which is exactly what §7.3 point 6
        forbids ("a restart does not silently resume autonomy").
        """
        await self._db.execute(
            "UPDATE cowork_zones SET status = ?, kill_switch = 1, paused_reason = ?, "
            "updated_at = ? WHERE id = ?",
            (ZoneRunState.KILLED, "kill switch engaged", iso(now()), zone_id),
        )
        return await self.get(zone_id)

    # ------------------------------------------------------------------
    # Members
    # ------------------------------------------------------------------

    async def list_members(self, zone_id: str) -> tuple[CoworkMember, ...]:
        rows = await self._db.fetch_all(
            f"SELECT {_MEMBER_COLUMNS} FROM cowork_members "
            "WHERE zone_id = ? ORDER BY agent_name",
            (zone_id,),
        )
        return tuple(to_member(row) for row in rows)

    async def upsert_member(
        self,
        zone_id: str,
        agent_name: str,
        *,
        capabilities: Sequence[str] = (),
        permission_scopes: Sequence[str] = (),
        enabled: bool = True,
    ) -> CoworkMember:
        """Register an agent as a member of a zone, or update its record.

        Idempotent on ``(zone_id, agent_name)`` — the schema's UNIQUE
        constraint — so re-registering members at every startup (which is
        what configuration-driven membership does) neither duplicates
        rows nor needs the caller to check first.
        """
        async with self._db.transaction() as tx:
            existing = await tx.fetch_one(
                "SELECT id FROM cowork_members WHERE zone_id = ? AND agent_name = ?",
                (zone_id, agent_name),
            )
            member_id = str(existing["id"]) if existing else str(uuid.uuid4())
            if existing is None:
                await tx.execute(
                    "INSERT INTO cowork_members "
                    "(id, zone_id, agent_name, capabilities, permission_scopes, "
                    " enabled, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        member_id,
                        zone_id,
                        agent_name,
                        dump_list(capabilities),
                        dump_list(permission_scopes),
                        int(enabled),
                        iso(now()),
                    ),
                )
            else:
                await tx.execute(
                    "UPDATE cowork_members SET capabilities = ?, permission_scopes = ?, "
                    "enabled = ? WHERE id = ?",
                    (
                        dump_list(capabilities),
                        dump_list(permission_scopes),
                        int(enabled),
                        member_id,
                    ),
                )
            row = await tx.fetch_one(
                f"SELECT {_MEMBER_COLUMNS} FROM cowork_members WHERE id = ?", (member_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("member upsert did not persist")
            return to_member(row)
