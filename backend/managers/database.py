"""Database Manager (Phase 3) — the ONLY component that touches the storage
engine (DATABASE.md §2/§17: "Applications never access storage directly").

This is the single file in the codebase allowed to import ``aiosqlite``
(enforced by ``tests/unit/test_database_boundary.py``, mirroring the
provider-SDK boundary test). Nothing above it knows the engine is SQLite:
callers (the conversation store, the Memory Manager) speak a generic async
query API and receive plain ``dict`` rows — never an ``aiosqlite`` type.
That is what makes the deliberate SQLite-vs-PostgreSQL deviation from
DATABASE.md §18 a Database-Manager-internal choice rather than a rewrite of
the memory path: swapping the engine reimplements this class only.

**Engine deviation, flagged (per the phase brief):** DATABASE.md §18 lists
Conversations under PostgreSQL and calls a wrong backend "an architectural
violation." Phase 3 uses SQLite deliberately — single-user, local-first, no
server/Docker dependency — while HONORING §2's core rule (engine isolated
behind this manager). Doc sections that would need updating to adopt it:
DATABASE.md §1, §3, §4, §18, §33.

**Concurrency model.** One connection, guarded by a single ``asyncio.Lock``
around every operation. aiosqlite already serializes individual statements
on its worker thread, but a multi-statement transaction could otherwise be
interleaved by another coroutine's write sneaking between two awaits (the
"race between concurrent readers/writers" seam). Serializing all access
removes that class of bug by construction — correct and more than fast
enough for a single local user. WAL mode is still set for durable, atomic
commits and crash safety; a read/write connection split is a future
optimization behind this same API.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from backend.core.interfaces import IManager
from backend.managers.migrations import MIGRATIONS, Migration

logger = logging.getLogger(__name__)

# Bound parameter values SQLite accepts natively.
SqlParam = str | int | float | bytes | None
Params = Sequence[SqlParam]


class DatabaseError(Exception):
    """A database-layer failure that stays inside the engine boundary —
    callers never see a raw ``aiosqlite`` exception (same containment as
    the provider adapters' normalized errors).
    """


class _Transaction:
    """Handle yielded by ``DatabaseManager.transaction()``. Executes reads
    and writes on the shared connection; the surrounding context commits
    once on success or rolls back on any exception, so a multi-statement
    change (e.g. supersede-old + insert-new) is atomic.

    Reads are exposed alongside writes so a caller can decide *based on
    what it reads* and have that decision be atomic with the write it
    then makes. The Cowork Zone needs exactly that shape in two places
    (Phase 0): collapsing a duplicate task onto an existing one, and
    taking a surface lock only if the current holder's TTL has expired.
    Doing either as a separate ``fetch_one`` followed by ``execute``
    would leave a window between the two for another coroutine to act —
    the classic check-then-act race. Inside ``transaction()`` there is no
    such window, because the whole block holds the manager's lock.
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: Params = ()) -> None:
        await self._conn.execute(sql, tuple(params))

    async def fetch_one(self, sql: str, params: Params = ()) -> dict[str, Any] | None:
        """Read one row inside the transaction. See the class docstring
        for why reading here rather than before it matters."""
        cursor = await self._conn.execute(sql, tuple(params))
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row is not None else None

    async def fetch_all(self, sql: str, params: Params = ()) -> list[dict[str, Any]]:
        """Read rows inside the transaction."""
        cursor = await self._conn.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        await cursor.close()
        return [dict(row) for row in rows]


class DatabaseManager(IManager):
    """Owns the SQLite connection, pragmas, migrations, and the async query
    API every repository goes through.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        # Guards ALL access to the single connection (see module docstring).
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # IManager lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Open the connection, set durability/safety pragmas, and migrate
        to the current schema. Tied to ``ServiceRegistry.start_all()``.
        """
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._db_path)
        conn.row_factory = aiosqlite.Row
        # WAL: durable, atomic commits with fast, non-blocking reads.
        # foreign_keys: SQLite defaults them OFF; §19 requires enforcement.
        # synchronous=NORMAL is the safe, standard pairing with WAL.
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.commit()
        self._conn = conn
        applied = await self._migrate()
        logger.info(
            "database initialized",
            extra={
                "event": "DatabaseInitialized",
                "path": str(self._db_path),
                "migrations_applied": applied,
                "schema_version": await self._current_version(),
            },
        )

    async def shutdown(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def health(self) -> dict[str, Any]:
        """Real connectivity check — an actual query, not a hardcoded
        string (same honesty as the provider /health checks).
        """
        try:
            row = await self.fetch_one("SELECT 1 AS ok")
            version = await self._current_version()
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return {"status": "unhealthy", "engine": "sqlite", "error": str(exc)}
        healthy = bool(row and row.get("ok") == 1)
        return {
            "status": "healthy" if healthy else "unhealthy",
            "engine": "sqlite",
            "schema_version": version,
        }

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        return {"engine": "sqlite", "path": str(self._db_path)}

    # ------------------------------------------------------------------
    # Query API (the only way any repository reaches storage)
    # ------------------------------------------------------------------

    async def fetch_all(self, sql: str, params: Params = ()) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(sql, tuple(params))
            rows = await cursor.fetchall()
            await cursor.close()
        return [dict(row) for row in rows]

    async def fetch_one(self, sql: str, params: Params = ()) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(sql, tuple(params))
            row = await cursor.fetchone()
            await cursor.close()
        return dict(row) if row is not None else None

    async def execute(self, sql: str, params: Params = ()) -> None:
        """One write, committed immediately, under the global lock."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(sql, tuple(params))
            await conn.commit()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Transaction]:
        """Atomic multi-statement write. Holds the global lock for the whole
        block so no other operation interleaves; commits on success, rolls
        back on any exception.
        """
        conn = self._require_conn()
        async with self._lock:
            try:
                yield _Transaction(conn)
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Migrations
    # ------------------------------------------------------------------

    async def _migrate(self) -> list[int]:
        """Apply every migration whose version isn't yet recorded, in order.
        Idempotent: a second call applies nothing. Returns versions applied.
        """
        conn = self._require_conn()
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    INTEGER PRIMARY KEY,
                name       TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """)
        await conn.commit()
        cursor = await conn.execute("SELECT version FROM schema_migrations")
        done = {int(r["version"]) for r in await cursor.fetchall()}
        await cursor.close()

        applied: list[int] = []
        for migration in sorted(MIGRATIONS, key=lambda m: m.version):
            if migration.version in done:
                continue
            await self._apply_migration(conn, migration)
            applied.append(migration.version)
        return applied

    async def _apply_migration(self, conn: aiosqlite.Connection, migration: Migration) -> None:
        """Apply one migration and record it, all in a single transaction —
        so a failure leaves the schema untouched and the version unrecorded
        (all-or-nothing), and a re-run skips it (idempotent).
        """
        try:
            await conn.execute("BEGIN")
            for statement in migration.statements:
                await conn.execute(statement)
            await conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, datetime.now(UTC).isoformat()),
            )
            await conn.commit()
        except Exception as exc:
            await conn.rollback()
            raise DatabaseError(
                f"migration {migration.version} ({migration.name!r}) failed: {exc}"
            ) from exc

    async def _current_version(self) -> int:
        conn = self._require_conn()
        cursor = await conn.execute("SELECT MAX(version) AS v FROM schema_migrations")
        row = await cursor.fetchone()
        await cursor.close()
        return int(row["v"]) if row is not None and row["v"] is not None else 0

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise DatabaseError(
                "DatabaseManager.initialize() was not called (or failed); no connection."
            )
        return self._conn
