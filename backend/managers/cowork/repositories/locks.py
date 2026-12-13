"""Data access for ``surface_locks``.

The whole point of this table is that exactly one holder can own a
``surface_key`` at a time (COWORK_ZONE.md §5.3). That guarantee is
structural — ``surface_key`` is the PRIMARY KEY — and the acquire path
below never weakens it into a check-then-act.
"""

from __future__ import annotations

from datetime import timedelta

from backend.managers.cowork.models import SurfaceLock
from backend.managers.cowork.repositories._mapping import iso, now, to_lock
from backend.managers.database import DatabaseManager

_COLUMNS = "surface_key, zone_id, holder_agent, acquired_at, expires_at"


class SurfaceLockRepository:
    """Reads and writes surface lock rows."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get(self, surface_key: str) -> SurfaceLock | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM surface_locks WHERE surface_key = ?", (surface_key,)
        )
        return None if row is None else to_lock(row)

    async def list_held(self, zone_id: str) -> tuple[SurfaceLock, ...]:
        """Currently-held, unexpired locks in a zone.

        Filters on expiry in the query rather than returning rows and
        letting the caller judge: an expired row is not a held lock, and
        showing one in the UI's status panel would misreport the zone.
        """
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM surface_locks "
            "WHERE zone_id = ? AND expires_at > ? ORDER BY surface_key",
            (zone_id, iso(now())),
        )
        return tuple(to_lock(row) for row in rows)

    async def try_acquire(
        self, *, surface_key: str, zone_id: str, holder_agent: str, ttl_seconds: int
    ) -> tuple[SurfaceLock, bool]:
        """Take the lock if it is free or expired.

        Returns ``(lock, acquired)``. When ``acquired`` is False the
        returned lock is the *current holder's* — the caller reports that
        holder in its ``SurfaceBusy`` error, which is what makes a
        contended surface debuggable instead of just refused.

        Three cases, resolved in one transaction so no two callers can
        both conclude the lock is free:

        1. No row — insert and win.
        2. Row exists but ``expires_at`` has passed — the previous
           holder crashed or overran its TTL, so take it over. This is
           why the lock is TTL-bounded: a crashed agent must not hold an
           external surface forever, which is the same "never wedge the
           board" property the task lease provides.
        3. Row exists and is live — refuse, and report who holds it.

        Re-entrant for the same holder: an agent that already owns the
        key refreshes its TTL rather than being told it is busy by
        itself.
        """
        stamp = now()
        expires = stamp + timedelta(seconds=ttl_seconds)
        async with self._db.transaction() as tx:
            current = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM surface_locks WHERE surface_key = ?",
                (surface_key,),
            )
            if current is not None:
                held = to_lock(current)
                if held.expires_at > stamp and held.holder_agent != holder_agent:
                    return held, False
                await tx.execute(
                    "UPDATE surface_locks SET zone_id = ?, holder_agent = ?, "
                    "acquired_at = ?, expires_at = ? WHERE surface_key = ?",
                    (zone_id, holder_agent, iso(stamp), iso(expires), surface_key),
                )
            else:
                await tx.execute(
                    f"INSERT INTO surface_locks ({_COLUMNS}) VALUES (?, ?, ?, ?, ?)",
                    (surface_key, zone_id, holder_agent, iso(stamp), iso(expires)),
                )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM surface_locks WHERE surface_key = ?",
                (surface_key,),
            )
            if row is None:  # pragma: no cover - write then miss is impossible
                raise RuntimeError("surface lock write did not persist")
            return to_lock(row), True

    async def release(self, surface_key: str, holder_agent: str) -> bool:
        """Release a lock. True if this holder actually held it.

        The holder check is in the WHERE clause: an agent whose lease
        expired and whose lock was taken over must not be able to
        release the *new* holder's lock by finishing late.
        """
        async with self._db.transaction() as tx:
            row = await tx.fetch_one(
                "SELECT holder_agent FROM surface_locks WHERE surface_key = ?",
                (surface_key,),
            )
            if row is None or str(row["holder_agent"]) != holder_agent:
                return False
            await tx.execute(
                "DELETE FROM surface_locks WHERE surface_key = ? AND holder_agent = ?",
                (surface_key, holder_agent),
            )
            return True

    async def purge_expired(self) -> int:
        """Delete expired rows. Returns how many were removed.

        Housekeeping only — ``try_acquire`` already treats an expired row
        as free, so correctness never depends on this running. It keeps
        the table from accumulating dead rows for surfaces that are never
        touched again.
        """
        stamp = iso(now())
        async with self._db.transaction() as tx:
            rows = await tx.fetch_all(
                "SELECT surface_key FROM surface_locks WHERE expires_at <= ?", (stamp,)
            )
            if rows:
                await tx.execute("DELETE FROM surface_locks WHERE expires_at <= ?", (stamp,))
            return len(rows)
