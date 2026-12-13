"""Data access for ``cowork_tasks`` — the Zone Board's storage.

This module owns SQL and atomicity; the *rules* (which transitions are
legal, when a failure retries, what a lease expiry means) live in
``zone_board.py``. The split matters because the two have different
failure modes: a rule bug is a logic error you can unit-test in memory,
while an atomicity bug only shows up under concurrency.

**Atomicity here is transaction-scoped, not statement-scoped.** Claiming
and deduplicating both need "look, decide, write" to be indivisible.
``DatabaseManager.transaction()`` holds the manager's single lock for
the whole block, so the read and the write cannot be interleaved by
another coroutine. Written as portable SQL — no ``RETURNING``, no
``ON CONFLICT`` clause, no engine-specific locking hint — so moving to
PostgreSQL replaces the Database Manager rather than this file.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any

from backend.managers.cowork.models import (
    BoardSnapshot,
    CoworkTask,
    TaskPriority,
    TaskStatus,
    TaskType,
)
from backend.managers.cowork.repositories._mapping import (
    dump_json,
    iso,
    now,
    to_task,
)
from backend.managers.database import DatabaseManager

_COLUMNS = (
    "id, zone_id, type, status, priority, payload_json, dedupe_key, lease_owner, "
    "lease_expires_at, available_at, attempt_count, max_attempts, correlation_id, "
    "result_json, error_json, created_at, updated_at"
)


class TaskRepository:
    """Reads and writes board rows."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def get(self, task_id: str) -> CoworkTask | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM cowork_tasks WHERE id = ?", (task_id,)
        )
        return None if row is None else to_task(row)

    async def list_tasks(
        self, zone_id: str, *, status: TaskStatus | None = None, limit: int = 100
    ) -> tuple[CoworkTask, ...]:
        """Most recently updated first — what the UI board renders."""
        if status is None:
            rows = await self._db.fetch_all(
                f"SELECT {_COLUMNS} FROM cowork_tasks WHERE zone_id = ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (zone_id, limit),
            )
        else:
            rows = await self._db.fetch_all(
                f"SELECT {_COLUMNS} FROM cowork_tasks WHERE zone_id = ? AND status = ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (zone_id, status, limit),
            )
        return tuple(to_task(row) for row in rows)

    async def snapshot(self, zone_id: str) -> BoardSnapshot:
        """Task counts by status — §13's "board depth by status" metric.

        One grouped query rather than counting materialized DTOs, so the
        cost does not grow with board size.
        """
        rows = await self._db.fetch_all(
            "SELECT status, COUNT(*) AS n FROM cowork_tasks WHERE zone_id = ? "
            "GROUP BY status",
            (zone_id,),
        )
        return BoardSnapshot(counts={TaskStatus(r["status"]): int(r["n"]) for r in rows})

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    async def insert_or_get(
        self,
        *,
        zone_id: str,
        task_type: TaskType,
        status: TaskStatus,
        priority: TaskPriority,
        payload: Mapping[str, Any],
        correlation_id: str,
        dedupe_key: str | None,
        max_attempts: int,
    ) -> tuple[CoworkTask, bool]:
        """Insert a task, or return the existing one with the same key.

        Returns ``(task, created)``. ``created`` is False when a task
        with this ``dedupe_key`` already existed in this zone — §5.2's
        "re-delivered webhooks collapse into the existing task".

        The lookup and the insert share one transaction, so two
        concurrent submissions of the same key cannot both find nothing
        and both insert. The partial UNIQUE index on
        ``(zone_id, dedupe_key)`` remains as the schema-level backstop:
        if a future code path ever bypasses this method, the database
        still refuses the duplicate rather than quietly accepting it.
        """
        async with self._db.transaction() as tx:
            if dedupe_key is not None:
                existing = await tx.fetch_one(
                    f"SELECT {_COLUMNS} FROM cowork_tasks "
                    "WHERE zone_id = ? AND dedupe_key = ?",
                    (zone_id, dedupe_key),
                )
                if existing is not None:
                    return to_task(existing), False

            task_id = str(uuid.uuid4())
            stamp = now()
            await tx.execute(
                "INSERT INTO cowork_tasks "
                "(id, zone_id, type, status, priority, payload_json, dedupe_key, "
                " lease_owner, lease_expires_at, available_at, attempt_count, "
                " max_attempts, correlation_id, result_json, error_json, "
                " created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, ?, ?, NULL, NULL, ?, ?)",
                (
                    task_id,
                    zone_id,
                    task_type,
                    status,
                    int(priority),
                    dump_json(payload),
                    dedupe_key,
                    max_attempts,
                    correlation_id,
                    iso(stamp),
                    iso(stamp),
                ),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM cowork_tasks WHERE id = ?", (task_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("task insert did not persist")
            return to_task(row), True

    async def claim_next(
        self,
        zone_id: str,
        agent_id: str,
        *,
        lease_seconds: int,
        task_types: Collection[TaskType] | None = None,
    ) -> CoworkTask | None:
        """Lease the highest-priority claimable task, or return ``None``.

        ``task_types`` restricts the claim to types the caller can
        actually execute. ``None`` means no restriction.

        Claimable means ``queued`` and past its ``available_at`` gate —
        which is how a backed-off retry stays invisible until its delay
        elapses. Ordered by priority descending then age ascending, so a
        burst of ``CRITICAL`` work never starves behind older
        ``NORMAL`` work, and same-priority tasks stay FIFO.

        **The attempt counter increments here, at claim, not at
        failure.** An attempt is "a worker picked this up", which makes
        the counter bound crash loops too: a worker that dies mid-task
        without ever reporting a failure still burns an attempt, so a
        task that reliably kills its worker eventually stops being
        redelivered instead of cycling forever. Counting only reported
        failures would miss exactly the case the lease exists to handle.

        Select-then-update in one transaction: two workers cannot both
        see the same row as claimable, which is what makes the
        "two workers race" case resolve to exactly one winner.
        """
        stamp = now()
        # Type filter as an IN list rather than one comparison per call
        # site. ``None`` means "any type" and is what a direct caller
        # (a test, a manual drain) gets; a worker always passes the set
        # its agent declares, so no agent can claim work it cannot do.
        type_clause = ""
        type_params: tuple[str, ...] = ()
        if task_types is not None:
            wanted = tuple(str(task_type) for task_type in task_types)
            if not wanted:
                # An agent that handles nothing claims nothing. Returning
                # here rather than emitting ``IN ()``, which is a syntax
                # error in SQLite and silently matches nothing elsewhere.
                return None
            type_clause = f"  AND type IN ({', '.join('?' for _ in wanted)}) "
            type_params = wanted
        async with self._db.transaction() as tx:
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM cowork_tasks "
                "WHERE zone_id = ? AND status = ? "
                "  AND (available_at IS NULL OR available_at <= ?) "
                f"{type_clause}"
                "ORDER BY priority DESC, created_at ASC LIMIT 1",
                (zone_id, TaskStatus.QUEUED, iso(stamp), *type_params),
            )
            if row is None:
                return None
            task_id = str(row["id"])
            expires = stamp + timedelta(seconds=lease_seconds)
            await tx.execute(
                "UPDATE cowork_tasks SET status = ?, lease_owner = ?, "
                "lease_expires_at = ?, attempt_count = attempt_count + 1, "
                "updated_at = ? WHERE id = ?",
                (TaskStatus.LEASED, agent_id, iso(expires), iso(stamp), task_id),
            )
            claimed = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM cowork_tasks WHERE id = ?", (task_id,)
            )
            if claimed is None:  # pragma: no cover
                raise RuntimeError("claimed task vanished")
            return to_task(claimed)

    async def heartbeat(
        self, task_id: str, agent_id: str, *, lease_seconds: int
    ) -> datetime | None:
        """Extend the lease. Returns the new deadline, or ``None``.

        ``None`` means this agent no longer holds the task — its lease
        already expired and someone else took it, or the task finished.
        The caller must treat that as "stop working": continuing would
        mean two agents on one task, which for a surface-owning agent is
        the correctness bug the board exists to prevent (§5.1).

        The ``lease_owner`` check is in the WHERE clause rather than a
        preceding read, so a lease cannot be stolen back in the gap
        between checking and extending.
        """
        stamp = now()
        expires = stamp + timedelta(seconds=lease_seconds)
        async with self._db.transaction() as tx:
            await tx.execute(
                "UPDATE cowork_tasks SET lease_expires_at = ?, updated_at = ? "
                "WHERE id = ? AND lease_owner = ? AND status IN (?, ?)",
                (
                    iso(expires),
                    iso(stamp),
                    task_id,
                    agent_id,
                    TaskStatus.LEASED,
                    TaskStatus.RUNNING,
                ),
            )
            row = await tx.fetch_one(
                "SELECT lease_owner, lease_expires_at, status FROM cowork_tasks "
                "WHERE id = ?",
                (task_id,),
            )
        if row is None or row["lease_owner"] != agent_id:
            return None
        if TaskStatus(row["status"]) not in (TaskStatus.LEASED, TaskStatus.RUNNING):
            return None
        return expires

    async def mark_running(self, task_id: str, agent_id: str) -> CoworkTask | None:
        """Move a leased task to ``running``. ``None`` if the lease was lost."""
        async with self._db.transaction() as tx:
            await tx.execute(
                "UPDATE cowork_tasks SET status = ?, updated_at = ? "
                "WHERE id = ? AND lease_owner = ? AND status = ?",
                (TaskStatus.RUNNING, iso(now()), task_id, agent_id, TaskStatus.LEASED),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM cowork_tasks WHERE id = ?", (task_id,)
            )
        if row is None:
            return None
        task = to_task(row)
        return task if task.status is TaskStatus.RUNNING else None

    async def finish(
        self,
        task_id: str,
        *,
        status: TaskStatus,
        result: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
    ) -> CoworkTask | None:
        """Move a task to a terminal status and clear its lease."""
        await self._db.execute(
            "UPDATE cowork_tasks SET status = ?, lease_owner = NULL, "
            "lease_expires_at = NULL, result_json = ?, error_json = ?, updated_at = ? "
            "WHERE id = ?",
            (
                status,
                None if result is None else dump_json(result),
                None if error is None else dump_json(error),
                iso(now()),
                task_id,
            ),
        )
        return await self.get(task_id)

    async def requeue(
        self,
        task_id: str,
        *,
        available_at: datetime | None,
        error: Mapping[str, Any] | None = None,
    ) -> CoworkTask | None:
        """Return a task to ``queued``, optionally gated by ``available_at``.

        Used by both retry-after-failure (with a backoff delay) and
        lease expiry (immediately claimable, since nothing failed — a
        worker simply stopped reporting).
        """
        await self._db.execute(
            "UPDATE cowork_tasks SET status = ?, lease_owner = NULL, "
            "lease_expires_at = NULL, available_at = ?, error_json = ?, "
            "updated_at = ? WHERE id = ?",
            (
                TaskStatus.QUEUED,
                iso(available_at),
                None if error is None else dump_json(error),
                iso(now()),
                task_id,
            ),
        )
        return await self.get(task_id)

    async def find_expired_leases(self, zone_id: str) -> tuple[CoworkTask, ...]:
        """Tasks whose lease deadline has passed while still held.

        Read-only: the board decides what happens to each (requeue, or
        fail if attempts are exhausted) and publishes the events. Keeping
        the query separate from the action is what lets the board emit
        one ``cowork.task.lease_expired`` per task with the right
        correlation id.
        """
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM cowork_tasks "
            "WHERE zone_id = ? AND status IN (?, ?) AND lease_expires_at <= ? "
            "ORDER BY lease_expires_at ASC",
            (zone_id, TaskStatus.LEASED, TaskStatus.RUNNING, iso(now())),
        )
        return tuple(to_task(row) for row in rows)

    async def set_status(self, task_id: str, status: TaskStatus) -> CoworkTask | None:
        """Set status without touching the lease. For ``created -> queued``."""
        await self._db.execute(
            "UPDATE cowork_tasks SET status = ?, updated_at = ? WHERE id = ?",
            (status, iso(now()), task_id),
        )
        return await self.get(task_id)
