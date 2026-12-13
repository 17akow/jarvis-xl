"""The Zone Board — task state machine, leases, dedupe, retry.

COWORK_ZONE.md §5.2's lifecycle, implemented as an explicit transition
table rather than scattered ``if status ==`` checks. The table is the
specification: anything not in it is rejected, so adding a state means
declaring what it may become, and a typo cannot silently invent a legal
path.

    created ──► queued ──► leased ──► running ──┬──► completed
                             ▲                  ├──► failed ──► retry ──► queued
                             │                  └──► escalated
                             └──── lease expired (heartbeat lost)

**What this module owns:** the rules. Which transitions are legal, when
a failure retries versus stays failed, how long a backoff lasts, and
which ``cowork.task.*`` events each change publishes. It holds no SQL —
storage and atomicity live in ``repositories/tasks.py``. The split is
deliberate: rule bugs are unit-testable in memory, concurrency bugs are
not, and mixing them makes both harder to see.

**Why leases at all** (§5.1): two agents acting on one Instagram thread
is a correctness bug, not a merge conflict. A lease makes work
exclusively owned for a bounded time, and bounded is the important half
— an agent that crashes holding a lease must not wedge the board
forever. When the lease expires the task returns to ``queued`` and
someone else picks it up (§18's Phase 0 exit criterion, "leases expire
correctly").

**Event payloads carry identifiers, not content.** §9 requires no
secrets in payloads and says message bodies are referenced by ID where
content is sensitive. A task payload is arbitrary caller-supplied data —
a DM body, once channels exist — so it is never published. Events carry
task id, zone, type, status and attempt counters, which is what a
timeline and a correlation-id trace actually need.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta

from backend.core.interfaces import (
    Event,
    IEventBus,
    TaskSubmission,
    TaskType,
)
from backend.core.logging import get_correlation_id
from backend.core.result import ErrorResult, Ok, Result
from backend.events.types import COWORK_SOURCE, CoworkEvent, make_event
from backend.managers.cowork.models import (
    DEFAULT_LEASE_SECONDS,
    BoardSnapshot,
    CoworkErrorCode,
    CoworkTask,
    TaskResult,
    TaskStatus,
    backoff_seconds,
)
from backend.managers.cowork.repositories._mapping import now
from backend.managers.cowork.repositories.tasks import TaskRepository

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The state machine
# ---------------------------------------------------------------------------

LEGAL_TRANSITIONS: Mapping[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset({TaskStatus.QUEUED}),
    TaskStatus.QUEUED: frozenset({TaskStatus.LEASED}),
    # A leased task may start running, lose its lease back to the queue,
    # exhaust its attempts on that expiry, or be escalated by an operator
    # before it ever starts.
    TaskStatus.LEASED: frozenset(
        {TaskStatus.RUNNING, TaskStatus.QUEUED, TaskStatus.FAILED, TaskStatus.ESCALATED}
    ),
    TaskStatus.RUNNING: frozenset(
        {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.ESCALATED, TaskStatus.QUEUED}
    ),
    # Retry. §5.2's "failed -> retry (backoff) -> queued".
    TaskStatus.FAILED: frozenset({TaskStatus.QUEUED}),
    TaskStatus.COMPLETED: frozenset(),
    # Terminal in this phase. §5.2 continues into awaiting_human ->
    # approved/rejected; approvals are an explicit non-goal here, so
    # those states do not exist rather than existing unreachable.
    TaskStatus.ESCALATED: frozenset(),
}


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    """True if ``current -> target`` is a legal move."""
    return target in LEGAL_TRANSITIONS.get(current, frozenset())


def _invalid(current: TaskStatus, target: TaskStatus, task_id: str) -> ErrorResult:
    return ErrorResult(
        code=CoworkErrorCode.INVALID_TRANSITION,
        message=f"cannot move task from {current} to {target}",
        details={"task_id": task_id, "from": str(current), "to": str(target)},
    )


def _not_found(task_id: str) -> ErrorResult:
    return ErrorResult(
        code=CoworkErrorCode.TASK_NOT_FOUND,
        message="no such task",
        details={"task_id": task_id},
    )


class ZoneBoard:
    """The work queue and state of record for one zone's tasks.

    Constructor injection (INTERFACES.md §24): the repository and event
    bus are supplied, never constructed here, so the board is testable
    against a real database and a real bus without a running application.
    """

    def __init__(
        self,
        tasks: TaskRepository,
        events: IEventBus,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self._tasks = tasks
        self._events = events
        self._lease_seconds = lease_seconds

    @property
    def lease_seconds(self) -> int:
        return self._lease_seconds

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def get(self, task_id: str) -> CoworkTask | None:
        return await self._tasks.get(task_id)

    async def list_tasks(
        self, zone_id: str, *, status: TaskStatus | None = None, limit: int = 100
    ) -> tuple[CoworkTask, ...]:
        return await self._tasks.list_tasks(zone_id, status=status, limit=limit)

    async def snapshot(self, zone_id: str) -> BoardSnapshot:
        return await self._tasks.snapshot(zone_id)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def submit(self, zone_id: str, submission: TaskSubmission) -> Result[CoworkTask]:
        """Put work on the board, collapsing duplicates.

        The task is inserted as ``created`` and moved to ``queued``
        immediately, so ``created`` is a real, observable state in the
        event stream without ever being a state a task sits in. §5.2
        lists both and explains neither; this is the reading that makes
        both meaningful.

        A re-submitted ``dedupe_key`` returns the existing task and
        publishes nothing — the caller cannot distinguish the two cases,
        which is what makes a redelivered webhook safe to submit
        blindly (§5.2).
        """
        # Mint one if there is none. A task submitted outside a request
        # (a scheduled run, a worker) has no ambient correlation id, and
        # storing "" would leave the row untraceable while its events
        # each invented a different id — §13 requires that one
        # correlation_id reconstruct the whole chain, so the task and its
        # events must agree on it from the start.
        correlation_id = submission.correlation_id or get_correlation_id() or str(uuid.uuid4())
        task, created = await self._tasks.insert_or_get(
            zone_id=zone_id,
            task_type=submission.task_type,
            status=TaskStatus.CREATED,
            priority=submission.priority,
            payload=submission.payload,
            correlation_id=correlation_id,
            dedupe_key=submission.dedupe_key,
            max_attempts=submission.max_attempts,
        )
        if not created:
            logger.info(
                "duplicate task collapsed",
                extra={
                    "event": "CoworkTaskDeduped",
                    "task_id": task.id,
                    "dedupe_key": submission.dedupe_key,
                    "correlation_id": task.correlation_id,
                },
            )
            return Ok(task)

        queued = await self._tasks.set_status(task.id, TaskStatus.QUEUED)
        if queued is None:  # pragma: no cover - just inserted
            return _not_found(task.id)
        await self._publish(CoworkEvent.TASK_CREATED, queued)
        return Ok(queued)

    async def claim(
        self,
        zone_id: str,
        agent_id: str,
        *,
        task_types: Collection[TaskType] | None = None,
    ) -> Result[CoworkTask | None]:
        """Lease the next claimable task for ``agent_id``.

        ``Ok(None)`` when the board has nothing claimable — an empty
        board is a normal state, not a failure.

        ``task_types`` restricts the claim to what the caller can execute.
        ``None`` means unrestricted, which is right for a direct caller
        draining a board by hand and wrong for a worker: see
        ``ZoneWorker``, which always passes its agent's declared set.
        """
        task = await self._tasks.claim_next(
            zone_id, agent_id, lease_seconds=self._lease_seconds, task_types=task_types
        )
        if task is None:
            return Ok(None)
        await self._publish(CoworkEvent.TASK_CLAIMED, task, agent_id=agent_id)
        return Ok(task)

    async def begin(self, task_id: str, agent_id: str) -> Result[CoworkTask]:
        """Move a claimed task to ``running``.

        Fails with ``LEASE_NOT_HELD`` if the lease was lost in between —
        which the worker must treat as "stop", since continuing would put
        two agents on one task.
        """
        task = await self._tasks.get(task_id)
        if task is None:
            return _not_found(task_id)
        if not can_transition(task.status, TaskStatus.RUNNING):
            return _invalid(task.status, TaskStatus.RUNNING, task_id)

        started = await self._tasks.mark_running(task_id, agent_id)
        if started is None:
            return ErrorResult(
                code=CoworkErrorCode.LEASE_NOT_HELD,
                message="lease is no longer held by this agent",
                details={"task_id": task_id, "agent_id": agent_id},
            )
        return Ok(started)

    async def heartbeat(self, task_id: str, agent_id: str) -> Result[datetime]:
        """Extend the lease, proving the agent is still alive.

        ``LEASE_NOT_HELD`` means the lease expired and the task moved on.
        """
        deadline = await self._tasks.heartbeat(
            task_id, agent_id, lease_seconds=self._lease_seconds
        )
        if deadline is None:
            return ErrorResult(
                code=CoworkErrorCode.LEASE_NOT_HELD,
                message="lease is no longer held by this agent",
                details={"task_id": task_id, "agent_id": agent_id},
            )
        return Ok(deadline)

    async def complete(self, task_id: str, result: TaskResult) -> Result[None]:
        """Record an outcome: success, retry, or terminal failure.

        A failed result with attempts remaining goes back to ``queued``
        behind an exponential backoff rather than ending the task. With
        attempts exhausted it stays ``failed``. Both publish
        ``cowork.task.failed`` — the distinction a subscriber cares about
        is in the payload's ``will_retry``, not in a different event
        name, because a timeline should show every failure whether or not
        it was the last one.
        """
        task = await self._tasks.get(task_id)
        if task is None:
            return _not_found(task_id)

        target = TaskStatus.COMPLETED if result.succeeded else TaskStatus.FAILED
        if not can_transition(task.status, target):
            return _invalid(task.status, target, task_id)

        if result.succeeded:
            finished = await self._tasks.finish(
                task_id, status=TaskStatus.COMPLETED, result=dict(result.output)
            )
            if finished is None:  # pragma: no cover
                return _not_found(task_id)
            await self._publish(CoworkEvent.TASK_COMPLETED, finished)
            return Ok(None)

        error = {
            "code": result.error_code or "unspecified",
            "message": result.error_message or "",
        }
        will_retry = not task.attempts_exhausted
        if will_retry:
            delay = backoff_seconds(task.attempt_count)
            requeued = await self._tasks.requeue(
                task_id, available_at=now() + timedelta(seconds=delay), error=error
            )
            if requeued is None:  # pragma: no cover
                return _not_found(task_id)
            await self._publish(
                CoworkEvent.TASK_FAILED,
                requeued,
                will_retry=True,
                retry_in_seconds=delay,
                error_code=error["code"],
            )
            return Ok(None)

        failed = await self._tasks.finish(task_id, status=TaskStatus.FAILED, error=error)
        if failed is None:  # pragma: no cover
            return _not_found(task_id)
        await self._publish(
            CoworkEvent.TASK_FAILED, failed, will_retry=False, error_code=error["code"]
        )
        return Ok(None)

    async def escalate(self, task_id: str, reason: str) -> Result[None]:
        """Hand a task to a human and stop working it.

        Phase 0 scope: transitions to ``escalated`` and publishes
        ``cowork.task.escalated``. §5.2 also has escalation write an
        approval request and publish ``approval.requested``; approvals
        are a non-goal here, so that half is absent rather than stubbed.
        """
        task = await self._tasks.get(task_id)
        if task is None:
            return _not_found(task_id)
        if not can_transition(task.status, TaskStatus.ESCALATED):
            return _invalid(task.status, TaskStatus.ESCALATED, task_id)

        escalated = await self._tasks.finish(
            task_id, status=TaskStatus.ESCALATED, error={"reason": reason}
        )
        if escalated is None:  # pragma: no cover
            return _not_found(task_id)
        await self._publish(CoworkEvent.TASK_ESCALATED, escalated, reason=reason)
        return Ok(None)

    async def sweep_expired_leases(self, zone_id: str) -> tuple[CoworkTask, ...]:
        """Return timed-out tasks to the queue. Returns those affected.

        This is the mechanism behind "a crashed agent never wedges the
        board" (§5.2). A task whose holder stopped heartbeating goes back
        to ``queued`` immediately — no backoff, because nothing failed;
        a worker simply stopped reporting, and the work is still due.

        A task that has also exhausted its attempts becomes ``failed``
        instead. Without that, a task that reliably kills whatever claims
        it would be redelivered forever, and the board would look busy
        while making no progress.
        """
        expired = await self._tasks.find_expired_leases(zone_id)
        swept: list[CoworkTask] = []
        for task in expired:
            if task.attempts_exhausted:
                updated = await self._tasks.finish(
                    task.id,
                    status=TaskStatus.FAILED,
                    error={
                        "code": "lease_expired",
                        "message": "lease expired with no attempts remaining",
                    },
                )
            else:
                updated = await self._tasks.requeue(task.id, available_at=None)
            if updated is None:  # pragma: no cover - row read moments ago
                continue
            logger.warning(
                "lease expired",
                extra={
                    "event": "CoworkLeaseExpired",
                    "task_id": task.id,
                    "previous_owner": task.lease_owner,
                    "attempt_count": task.attempt_count,
                    "requeued": updated.status is TaskStatus.QUEUED,
                    "correlation_id": task.correlation_id,
                },
            )
            await self._publish(
                CoworkEvent.TASK_LEASE_EXPIRED,
                updated,
                previous_owner=task.lease_owner,
                requeued=updated.status is TaskStatus.QUEUED,
            )
            swept.append(updated)
        return tuple(swept)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    async def _publish(self, event_type: CoworkEvent, task: CoworkTask, **extra: object) -> None:
        """Publish a task event on the task's own correlation id.

        Stamping the *task's* correlation id — not the ambient one —
        is what satisfies §13's traceability requirement: a task
        submitted during one request and executed minutes later by a
        worker still reports the trace it was created on, so
        ``correlation_id`` reconstructs the whole chain.

        The task payload is deliberately not included (§9, §23).
        """
        event: Event = make_event(
            event_type,
            source=COWORK_SOURCE,
            payload={
                "task_id": task.id,
                "zone_id": task.zone_id,
                "task_type": str(task.task_type),
                "status": str(task.status),
                "priority": int(task.priority),
                "attempt_count": task.attempt_count,
                "max_attempts": task.max_attempts,
                **extra,
            },
            correlation_id=task.correlation_id,
        )
        await self._events.publish(event)
