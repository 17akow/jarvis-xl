"""Database Manager (Phase 3): migrations, pragmas, real health, and
transaction atomicity. The engine boundary — nothing above it runs SQL — is
checked separately in ``test_database_boundary.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from backend.managers.database import DatabaseError, DatabaseManager


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[DatabaseManager]:
    manager = DatabaseManager(tmp_path / "jarvis.db")
    await manager.initialize()
    try:
        yield manager
    finally:
        await manager.shutdown()


class TestMigrations:
    async def test_fresh_db_migrates_to_current_schema(self, db: DatabaseManager) -> None:
        tables = await db.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        names = {t["name"] for t in tables}
        assert {"sessions", "conversations", "messages", "facts", "schema_migrations"} <= names

    async def test_running_migrations_twice_is_idempotent(self, tmp_path: Path) -> None:
        path = tmp_path / "jarvis.db"
        first = DatabaseManager(path)
        await first.initialize()
        v1 = await first.fetch_all("SELECT version FROM schema_migrations")
        await first.shutdown()

        # A second manager on the SAME file re-runs migrations — applies none.
        second = DatabaseManager(path)
        await second.initialize()
        try:
            v2 = await second.fetch_all("SELECT version FROM schema_migrations")
        finally:
            await second.shutdown()

        assert v1 == v2  # no duplicate rows, nothing re-applied


class TestPragmas:
    async def test_wal_and_foreign_keys_are_on(self, db: DatabaseManager) -> None:
        journal = await db.fetch_one("PRAGMA journal_mode")
        fk = await db.fetch_one("PRAGMA foreign_keys")
        assert journal is not None and journal["journal_mode"] == "wal"
        assert fk is not None and fk["foreign_keys"] == 1

    async def test_foreign_keys_are_enforced(self, db: DatabaseManager) -> None:
        # A message referencing a non-existent conversation must be rejected.
        with pytest.raises(Exception):  # noqa: B017,PT011 - aiosqlite IntegrityError
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) "
                "VALUES ('m1', 'no-such-conversation', 'user', 'hi', '2026-01-01')"
            )


class TestHealthCheck:
    async def test_health_runs_a_real_query(self, db: DatabaseManager) -> None:
        health = await db.health()
        assert health["status"] == "healthy"
        assert health["engine"] == "sqlite"
        assert health["schema_version"] >= 1

    async def test_health_is_unhealthy_before_initialize(self, tmp_path: Path) -> None:
        manager = DatabaseManager(tmp_path / "jarvis.db")  # not initialized
        health = await manager.health()
        assert health["status"] == "unhealthy"


class TestTransactionAtomicity:
    async def test_a_failing_transaction_rolls_back_all_statements(
        self, db: DatabaseManager
    ) -> None:
        await db.execute(
            "INSERT INTO sessions (id, title, created_at, updated_at) "
            "VALUES ('s1', NULL, '2026-01-01', '2026-01-01')"
        )
        # A transaction whose second statement violates a constraint must
        # leave NONE of its statements applied.
        with pytest.raises(Exception):  # noqa: B017,PT011
            async with db.transaction() as tx:
                await tx.execute(
                    "INSERT INTO sessions (id, title, created_at, updated_at) "
                    "VALUES ('s2', NULL, '2026-01-01', '2026-01-01')"
                )
                await tx.execute("INSERT INTO sessions (id) VALUES ('s1')")  # dup PK -> fails

        rows = await db.fetch_all("SELECT id FROM sessions ORDER BY id")
        assert [r["id"] for r in rows] == ["s1"]  # s2 rolled back, s1 survives

    async def test_require_conn_raises_a_typed_error(self, tmp_path: Path) -> None:
        manager = DatabaseManager(tmp_path / "jarvis.db")
        with pytest.raises(DatabaseError):
            await manager.fetch_one("SELECT 1")
