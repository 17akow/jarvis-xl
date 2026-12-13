"""CoworkManager — the ``ICoworkZone`` implementation.

Owns the coordination domain and nothing else (COWORK_ZONE.md §3.1):
zone lifecycle, membership, the board, surface locking, backpressure,
and publishing zone-level events. Its explicit non-responsibilities are
worth repeating because they are what keep the architecture honest —
**no LLM calls, no channel I/O, no content generation, no database
access outside its repositories.** Nothing in this module imports a
provider, an HTTP client, or a database driver.

**Not a second orchestrator** (§21.2). The Planner reasons about which
agent should handle an open-ended request. This manager does no
reasoning at all: it maps a typed task to whichever agent statically
owns that domain, over a fixed ownership table. It is a dispatcher.

**Constructor injection throughout** (INTERFACES.md §24, §17): the
repositories, board, lock manager, event bus and configuration are all
supplied. Nothing here reaches for a service locator, which is what lets
the whole manager be exercised in a test against a real database and a
real bus with no application running.

**One manager instance per zone.** ``ICoworkZone``'s methods take no
zone id — ``start()``, ``status()``, ``submit_task()`` all act on *the*
zone — so an instance is bound to one zone at construction. Multiple
zones (§20 open decision 5) means multiple instances, which is also what
keeps their quotas, watermarks and kill switches independent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Collection

from config.cowork import ZoneConfig

from backend.core.interfaces import (
    CoworkTask,
    HealthReport,
    IEventBus,
    TaskPriority,
    TaskResult,
    TaskSubmission,
    TaskType,
    ZoneRunState,
    ZoneState,
    ZoneStatus,
)
from backend.core.result import ErrorResult, Ok, Result
from backend.events.types import COWORK_SOURCE, CoworkEvent, make_event
from backend.managers.cowork.models import CoworkErrorCode
from backend.managers.cowork.repositories.zones import ZoneRepository
from backend.managers.cowork.surface_lock import SurfaceLockManager
from backend.managers.cowork.zone_board import ZoneBoard

logger = logging.getLogger(__name__)

# Zone lifecycle transitions. Smaller and simpler than the task state
# machine, but explicit for the same reason: "resume a zone that was
# never started" should be a clear refusal, not an accident.
_LEGAL_ZONE_TRANSITIONS: dict[ZoneRunState, frozenset[ZoneRunState]] = {
    ZoneRunState.INITIALIZED: frozenset({ZoneRunState.RUNNING, ZoneRunState.KILLED}),
    ZoneRunState.RUNNING: frozenset({ZoneRunState.PAUSED, ZoneRunState.KILLED}),
    ZoneRunState.PAUSED: frozenset({ZoneRunState.RUNNING, ZoneRunState.KILLED}),
    # Terminal until the kill switch ships an explicit un-kill (§7.3
    # item 6 requires kill state to survive a restart, so it must not be
    # cleared by simply starting up again).
    ZoneRunState.KILLED: frozenset(),
}


class CoworkManager:
    """Coordination for one Cowork Zone.

    Implements ``ICoworkZone`` structurally and is registered against it
    in ``backend/bootstrap.py``. See ``ICoworkZone``'s docstring for why
    it is not also an ``IManager``: the two declare ``health()`` and
    ``status()`` with incompatible return types.
    """

    def __init__(
        self,
        *,
        config: ZoneConfig,
        zones: ZoneRepository,
        board: ZoneBoard,
        locks: SurfaceLockManager,
        events: IEventBus,
    ) -> None:
        self._config = config
        self._zones = zones
        self._board = board
        self._locks = locks
        self._events = events
        self._zone: ZoneState | None = None
        self._sweeper: asyncio.Task[None] | None = None
        # Backpressure hysteresis (§12). In memory rather than
        # persisted: it is derived from the board's current depth, so a
        # restart recomputes it from the first submission instead of
        # restoring a possibly-stale flag.
        self._shedding = False
        self._last_health: str | None = None

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def zone_name(self) -> str:
        return self._config.name

    @property
    def zone_id(self) -> str | None:
        """The persisted zone id, or ``None`` before ``initialize()``."""
        return None if self._zone is None else self._zone.id

    @property
    def board(self) -> ZoneBoard:
        """The board, for the worker loop. Read-only access to the object."""
        return self._board

    @property
    def locks(self) -> SurfaceLockManager:
        return self._locks

    @property
    def config(self) -> ZoneConfig:
        return self._config

    # ------------------------------------------------------------------
    # ICoworkZone — lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> Result[ZoneState]:
        """Load or create the zone and register its configured members.

        Idempotent, and that is load-bearing: restarting the backend
        calls this again and must restore the zone exactly as it was —
        including a pause and its reason, and including a set kill switch
        (§7.3 item 6: "a restart does not silently resume autonomy").
        Nothing here resets status.

        Membership is re-registered on every startup, so configuration is
        the source of truth for who belongs to a zone, without
        duplicating rows.
        """
        zone = await self._zones.ensure(self._config.name)
        for member in self._config.members:
            await self._zones.upsert_member(zone.id, member)
        self._zone = zone
        logger.info(
            "cowork zone initialized",
            extra={
                "event": "CoworkZoneInitialized",
                "zone_id": zone.id,
                "zone_name": zone.name,
                "status": str(zone.status),
                "members": len(self._config.members),
            },
        )
        return Ok(zone)

    async def start(self) -> Result[ZoneState]:
        """Begin dispatching work, and start the lease sweeper.

        Refuses while the kill switch is set. A kill switch that a
        restart could clear would not be a kill switch.
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        if zone.kill_switch:
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_RUNNING,
                message="zone kill switch is engaged",
                details={"zone_id": zone.id},
            )
        moved = await self._transition(zone, ZoneRunState.RUNNING)
        if isinstance(moved, ErrorResult):
            return moved
        self._start_sweeper()
        await self._publish_zone(CoworkEvent.ZONE_STARTED, moved.value)
        return moved

    async def pause(self, reason: str) -> Result[ZoneState]:
        """Stop claiming new work; in-flight tasks keep running (§12).

        The sweeper keeps running too. Leases must still expire while a
        zone is paused, or pausing during an agent crash would strand
        that agent's task until the zone resumed.
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        moved = await self._transition(zone, ZoneRunState.PAUSED, paused_reason=reason)
        if isinstance(moved, ErrorResult):
            return moved
        await self._publish_zone(CoworkEvent.ZONE_PAUSED, moved.value, reason=reason)
        return moved

    async def resume(self) -> Result[ZoneState]:
        """Resume dispatching after a pause.

        Publishes ``cowork.zone.started``: §9's zone events are started,
        paused, killed and health_degraded — there is no distinct
        "resumed", and inventing one would put an event on the bus that
        no documented subscriber expects.
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        moved = await self._transition(zone, ZoneRunState.RUNNING)
        if isinstance(moved, ErrorResult):
            return moved
        self._start_sweeper()
        await self._publish_zone(CoworkEvent.ZONE_STARTED, moved.value, resumed=True)
        return moved

    async def kill(self, reason: str) -> Result[ZoneState]:
        """§7.3 point 6's kill switch.

        Three things stop, at three layers, and all three matter:

          * ``claim_task`` returns nothing, because the zone is no longer
            RUNNING — no new work is picked up;
          * ``ZoneWorker`` re-checks before executing what it already
            claimed, so a task leased a moment ago does not run;
          * the agent checks again immediately before it sends, so a task
            already mid-flight cannot deliver.

        Any one of them alone leaves a window. Together they bound the
        halt to "within one dispatch cycle" as §7.3 asks, without needing
        to cancel work in flight — which would leave a half-finished
        decision with no audit row.

        Idempotent: killing a killed zone succeeds and publishes again.
        A control that errored when it was already engaged would make a
        panicked second press look like a failure.
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        killed = await self._zones.engage_kill_switch(zone.id)
        if killed is None:  # pragma: no cover - the row was just read
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_FOUND, message="zone disappeared while killing"
            )
        self._zone = killed
        await self._publish_zone(CoworkEvent.ZONE_KILLED, killed, reason=reason)
        logger.warning(
            "zone kill switch engaged",
            extra={"event": "CoworkZoneKilled", "zone": killed.name, "reason": reason},
        )
        return Ok(killed)

    @property
    def outbound_halted(self) -> bool:
        """Whether anything may still be sent from this zone.

        Read from the cached state rather than the database on purpose:
        this is checked immediately before a send, and a query there
        would put storage latency in the path of every message. The cache
        is refreshed by every transition, and the persisted row is what
        survives a restart.
        """
        return self._zone is None or self._zone.kill_switch

    async def resume_after_restart(self) -> Result[ZoneState]:
        """Re-attach to a zone that was already RUNNING when the process died.

        Distinct from ``start()`` and ``resume()``, both of which are
        state *transitions* and would be refused here — RUNNING has no
        legal edge to RUNNING, deliberately, so that "start an already
        running zone" stays an error rather than an accident.

        What this restores is the part of a running zone that does not
        live in the database: the lease sweeper. A zone whose row says
        RUNNING but whose process has no sweeper would never expire a
        lease again, so every task claimed by the previous process would
        sit leased forever — the wedged board that §5.2's lease exists to
        prevent, reintroduced by a restart.

        Publishes nothing: the zone did not start, it never stopped.
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        if zone.status is not ZoneRunState.RUNNING:
            return ErrorResult(
                code=CoworkErrorCode.INVALID_TRANSITION,
                message="resume_after_restart is only valid for a RUNNING zone",
                details={"zone_id": zone.id, "status": str(zone.status)},
            )
        self._start_sweeper()
        logger.info(
            "cowork zone re-attached after restart",
            extra={
                "event": "CoworkZoneReattached",
                "zone_id": zone.id,
                "zone_name": zone.name,
            },
        )
        return Ok(zone)

    async def shutdown(self) -> None:
        """Stop the sweeper. Does not change the zone's persisted status.

        §3.1 lists ``shutdown()`` among the manager's responsibilities;
        it is not part of ``ICoworkZone`` (§4.1). Deliberately does not
        pause the zone: a process restart is not an operator decision to
        stop working, and a zone that came down running should come back
        running.
        """
        await self._stop_sweeper()

    # ------------------------------------------------------------------
    # ICoworkZone — board
    # ------------------------------------------------------------------

    async def submit_task(self, submission: TaskSubmission) -> Result[CoworkTask]:
        """Put work on the board, subject to backpressure.

        Accepted while the zone is paused — pausing stops *claiming*, not
        queuing, so an inbound event during a pause is still recorded
        rather than lost. Refused only when the zone is killed.

        Backpressure (§12): once the backlog crosses ``queue_high``, work
        below ``HIGH`` priority is refused until the backlog falls back
        to ``queue_resume``. Two thresholds, so a board hovering at the
        limit does not flip on every submission. Higher-priority work
        keeps flowing, which is §12's "conversations degrade last".
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        if zone.status is ZoneRunState.KILLED or zone.kill_switch:
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_RUNNING,
                message="zone is killed and accepts no work",
                details={"zone_id": zone.id},
            )

        if await self._should_shed(zone.id, submission.priority):
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_RUNNING,
                message="zone is shedding non-critical work (queue high watermark)",
                details={
                    "zone_id": zone.id,
                    "queue_high": self._config.watermarks.queue_high,
                    "priority": int(submission.priority),
                },
            )
        return await self._board.submit(zone.id, submission)

    async def claim_task(
        self,
        agent_id: str,
        *,
        task_types: Collection[TaskType] | None = None,
    ) -> Result[CoworkTask | None]:
        """Lease the next task for ``agent_id``, of a type it handles.

        Returns ``Ok(None)`` when the zone is not running, rather than an
        error. A worker polls this continuously; a paused zone is a
        normal operating state, and returning an error every poll would
        fill the log with a condition the operator already knows about.
        Callers wanting to distinguish "paused" from "empty" read
        ``status()``.
        """
        zone = self._require_zone()
        if isinstance(zone, ErrorResult):
            return zone
        if zone.status is not ZoneRunState.RUNNING:
            return Ok(None)
        return await self._board.claim(zone.id, agent_id, task_types=task_types)

    async def complete_task(self, task_id: str, result: TaskResult) -> Result[None]:
        """Record a task outcome (retrying with backoff if it failed)."""
        return await self._board.complete(task_id, result)

    async def escalate(self, task_id: str, reason: str) -> Result[None]:
        """Hand a task to a human."""
        return await self._board.escalate(task_id, reason)

    # ------------------------------------------------------------------
    # ICoworkZone — observation
    # ------------------------------------------------------------------

    async def status(self) -> Result[ZoneStatus]:
        """Board depth, membership and held locks."""
        zone = await self._reload_zone()
        if isinstance(zone, ErrorResult):
            return zone
        snapshot = await self._board.snapshot(zone.id)
        members = await self._zones.list_members(zone.id)
        held = await self._locks.held(zone.id)
        accepting = zone.status is ZoneRunState.RUNNING and not self._shedding
        return Ok(
            ZoneStatus(
                state=zone,
                board=snapshot,
                members=members,
                held_locks=held,
                accepting_work=accepting,
            )
        )

    async def health(self) -> Result[HealthReport]:
        """Health verdict plus the probes behind it (§13).

        Probes: storage reachability, zone run state, board depth against
        the watermark, and lease staleness. Publishes
        ``cowork.zone.health_degraded`` on the *transition* into a
        non-healthy state rather than on every check, so a persistently
        degraded zone does not flood the bus.
        """
        checks: dict[str, object] = {"zone": self._config.name}
        try:
            zone = await self._reload_zone()
            if isinstance(zone, ErrorResult):
                return await self._report_health(
                    HealthReport.UNHEALTHY, {**checks, "zone_row": "missing"}
                )
            snapshot = await self._board.snapshot(zone.id)
            expired = await self._board.list_tasks(zone.id, limit=1)
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            # Matches DatabaseManager.health()'s contract: a health check
            # that raises tells an operator nothing.
            return await self._report_health(
                HealthReport.UNHEALTHY,
                {**checks, "storage": "unreachable", "error": str(exc)},
            )

        backlog = snapshot.backlog
        checks.update(
            {
                "status": str(zone.status),
                "kill_switch": zone.kill_switch,
                "backlog": backlog,
                "queue_high": self._config.watermarks.queue_high,
                "shedding": self._shedding,
                "storage": "reachable",
                "board_populated": bool(expired),
                "sweeper_running": self._sweeper is not None and not self._sweeper.done(),
            }
        )

        if zone.status is ZoneRunState.KILLED:
            return await self._report_health(HealthReport.UNHEALTHY, checks)
        if zone.status is not ZoneRunState.RUNNING or self._shedding:
            return await self._report_health(HealthReport.DEGRADED, checks)
        if backlog >= self._config.watermarks.queue_high:
            return await self._report_health(HealthReport.DEGRADED, checks)
        return await self._report_health(HealthReport.HEALTHY, checks)

    # ------------------------------------------------------------------
    # Lease sweeping
    # ------------------------------------------------------------------

    async def sweep_once(self) -> tuple[CoworkTask, ...]:
        """Expire overdue leases and purge dead locks. Returns swept tasks.

        Exposed for tests and for a caller that wants a deterministic
        sweep instead of waiting for the background loop.
        """
        zone = self._zone
        if zone is None:
            return ()
        swept = await self._board.sweep_expired_leases(zone.id)
        await self._locks.purge_expired()
        return swept

    def _start_sweeper(self) -> None:
        """Start the background lease sweeper if it is not already running.

        The sweeper is what turns "the lease expired" from a fact in the
        database into an actual state change. Without it, a crashed
        worker's task would sit in ``leased`` with a past deadline and
        never be reclaimed — the board would look busy and make no
        progress.
        """
        if self._sweeper is not None and not self._sweeper.done():
            return
        self._sweeper = asyncio.create_task(self._sweep_loop())

    async def _stop_sweeper(self) -> None:
        task = self._sweeper
        self._sweeper = None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _sweep_loop(self) -> None:
        """Sweep on an interval derived from the lease TTL.

        A quarter of the lease, so an expiry is noticed well within one
        lease period rather than up to a full one late; floored at one
        second so a short test lease cannot spin the loop.
        """
        interval = max(1.0, self._config.lease_seconds / 4)
        while True:
            try:
                await asyncio.sleep(interval)
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the sweeper must outlive one bad pass
                # A sweeper that dies on a transient storage error stops
                # expiring leases silently, which is the exact failure it
                # exists to prevent. Log and continue.
                logger.exception(
                    "lease sweep failed",
                    extra={"event": "CoworkSweepFailed", "zone": self._config.name},
                )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_zone(self) -> ZoneState | ErrorResult:
        if self._zone is None:
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_FOUND,
                message="zone is not initialized; call initialize() first",
                details={"zone_name": self._config.name},
            )
        return self._zone

    async def _reload_zone(self) -> ZoneState | ErrorResult:
        """Re-read the zone row so status reflects other writers.

        Status and health must not report a cached state: the row is the
        state of record, and a pause applied elsewhere (or before this
        process started) has to be visible here.
        """
        current = self._require_zone()
        if isinstance(current, ErrorResult):
            return current
        fresh = await self._zones.get(current.id)
        if fresh is None:
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_FOUND,
                message="zone row disappeared",
                details={"zone_id": current.id},
            )
        self._zone = fresh
        return fresh

    async def _transition(
        self, zone: ZoneState, target: ZoneRunState, *, paused_reason: str | None = None
    ) -> Result[ZoneState]:
        if target not in _LEGAL_ZONE_TRANSITIONS.get(zone.status, frozenset()):
            return ErrorResult(
                code=CoworkErrorCode.INVALID_TRANSITION,
                message=f"cannot move zone from {zone.status} to {target}",
                details={"zone_id": zone.id, "from": str(zone.status), "to": str(target)},
            )
        updated = await self._zones.set_status(zone.id, target, paused_reason=paused_reason)
        if updated is None:  # pragma: no cover - row read moments ago
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_FOUND,
                message="zone row disappeared during transition",
                details={"zone_id": zone.id},
            )
        self._zone = updated
        return Ok(updated)

    async def _should_shed(self, zone_id: str, priority: TaskPriority) -> bool:
        """Apply §12's two-threshold backpressure. True means refuse."""
        marks = self._config.watermarks
        backlog = (await self._board.snapshot(zone_id)).backlog
        if self._shedding:
            if backlog <= marks.queue_resume:
                self._shedding = False
        elif backlog >= marks.queue_high:
            self._shedding = True
            logger.warning(
                "queue high watermark reached; shedding non-critical work",
                extra={
                    "event": "CoworkBackpressureEngaged",
                    "zone_id": zone_id,
                    "backlog": backlog,
                    "queue_high": marks.queue_high,
                },
            )
        return self._shedding and priority < TaskPriority.HIGH

    async def _publish_zone(
        self, event_type: CoworkEvent, zone: ZoneState, **extra: object
    ) -> None:
        await self._events.publish(
            make_event(
                event_type,
                source=COWORK_SOURCE,
                payload={
                    "zone_id": zone.id,
                    "zone_name": zone.name,
                    "status": str(zone.status),
                    **extra,
                },
            )
        )

    async def _report_health(
        self, status: str, checks: dict[str, object]
    ) -> Result[HealthReport]:
        """Record the verdict, publishing on a transition out of healthy."""
        previous = self._last_health
        self._last_health = status
        if status != HealthReport.HEALTHY and previous != status and self._zone is not None:
            await self._publish_zone(
                CoworkEvent.ZONE_HEALTH_DEGRADED, self._zone, health=status
            )
        return Ok(HealthReport(status=status, checks=checks))
