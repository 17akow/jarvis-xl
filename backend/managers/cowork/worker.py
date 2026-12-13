"""ZoneWorker — the claim / heartbeat / execute / complete loop.

COWORK_ZONE.md §12: "Each agent runs as a worker loop: claim -> lease
heartbeat -> execute -> complete. Concurrency per agent is a bounded
``asyncio.Semaphore``."

**Why a persistent loop does not break the stateless-agent rule.** §21.4
records this as a known, accepted deviation from AGENTS.md §26, and the
shape of this module is what makes it true rather than merely asserted:
the *loop* is long-lived, the agent's *state* is not. Every iteration
reloads everything it needs from the board, and killing a worker
mid-task loses nothing beyond an expired lease — which the board then
returns to the queue. Nothing accumulates in the worker between
iterations except its own concurrency semaphore.

**The heartbeat is the whole point.** A task is leased for a bounded
time; the worker renews while it works. If the process dies, renewal
stops, the lease lapses, and another worker picks the task up. That is
the mechanism behind "kill the worker mid-task, nothing is lost, nothing
is wedged". The heartbeat runs as a sibling task to execution rather
than between steps, because an agent that takes longer than one lease
period on a single step would otherwise lose a lease it is actively
working.

**Losing the lease cancels execution.** If a heartbeat comes back
``LEASE_NOT_HELD``, the task now belongs to somebody else, and finishing
it would mean two agents completing one task — for a surface-owning
agent, exactly the double-post bug §5.1 exists to prevent. The worker
stops immediately rather than reporting a result it no longer owns.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Protocol

from backend.core.interfaces import CoworkTask, TaskResult, TaskType
from backend.core.result import ErrorResult
from backend.managers.cowork.cowork_manager import CoworkManager
from backend.managers.cowork.models import CoworkErrorCode

logger = logging.getLogger(__name__)


class TaskExecutor(Protocol):
    """What a worker needs from an agent.

    A ``Protocol`` rather than an ABC: zone members are ordinary agents
    registered with the Agent Manager (§1.2), and the worker should not
    require them to inherit anything of its own. It needs a name and a
    way to run one task.
    """

    @property
    def name(self) -> str:
        """Agent name, used as the lease owner and in events."""
        ...

    @property
    def handles(self) -> frozenset[TaskType]:
        """The task types this agent owns.

        Required, not optional, and with no default. §21.2 defends
        ``CoworkManager`` as "a dispatcher over a fixed ownership table"
        rather than a second planner — this property is that table, held
        by the agent that owns the domain rather than in a central map
        that would drift from the agents it describes.

        An agent that declared nothing would claim nothing; an agent that
        could decline to declare would claim everything, which is the bug
        this exists to prevent.
        """
        ...

    async def execute(self, task: CoworkTask) -> TaskResult:
        """Run one task and report the outcome.

        Should return a failed ``TaskResult`` rather than raising for
        expected failures; the worker converts an exception into one, but
        a returned result carries a useful code and message.
        """
        ...


class ZoneWorker:
    """Runs one agent's claim/execute loop against a zone.

    Concurrency is bounded by an ``asyncio.Semaphore`` (§12): the worker
    will hold at most ``concurrency`` tasks in flight. That bound is what
    stops a large board from being claimed all at once and then leased to
    a worker that cannot heartbeat them all.
    """

    def __init__(
        self,
        manager: CoworkManager,
        executor: TaskExecutor,
        *,
        concurrency: int | None = None,
        poll_interval: float | None = None,
    ) -> None:
        self._manager = manager
        self._executor = executor
        config = manager.config
        limit = concurrency if concurrency is not None else config.worker_concurrency
        self._semaphore = asyncio.Semaphore(limit)
        self._concurrency = limit
        self._poll_interval = (
            poll_interval if poll_interval is not None else config.poll_interval_seconds
        )
        # Heartbeat at a third of the lease, so two renewals can be missed
        # before a lease actually lapses. Renewing at the deadline would
        # make any scheduling hiccup look like a dead worker.
        self._heartbeat_interval = max(0.1, manager.board.lease_seconds / 3)
        self._running = False
        self._loop_task: asyncio.Task[None] | None = None
        self._in_flight: set[asyncio.Task[None]] = set()

    @property
    def name(self) -> str:
        return self._executor.name

    @property
    def in_flight(self) -> int:
        return len(self._in_flight)

    @property
    def is_running(self) -> bool:
        return self._running

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Begin polling for work."""
        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._run())
        logger.info(
            "zone worker started",
            extra={
                "event": "CoworkWorkerStarted",
                "agent": self._executor.name,
                "concurrency": self._concurrency,
            },
        )

    async def stop(self, *, drain: bool = True) -> None:
        """Stop polling.

        ``drain=True`` waits for in-flight tasks to finish and report
        their results — the graceful path. ``drain=False`` cancels them,
        which deliberately leaves their leases to expire: it is the
        "worker killed mid-task" case, and the board recovering from it
        without help is the property being relied on, not a fallback.
        """
        self._running = False
        loop_task = self._loop_task
        self._loop_task = None
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task

        pending = tuple(self._in_flight)
        if not pending:
            return
        if drain:
            await asyncio.gather(*pending, return_exceptions=True)
        else:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        logger.info(
            "zone worker stopped",
            extra={
                "event": "CoworkWorkerStopped",
                "agent": self._executor.name,
                "drained": drain,
                "in_flight": len(pending),
            },
        )

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        while self._running:
            try:
                claimed = await self._claim_one()
                if not claimed:
                    # Nothing available (or the zone is paused). Sleeping
                    # here is what keeps an idle zone from spinning.
                    await asyncio.sleep(self._poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must outlive one bad pass
                logger.exception(
                    "worker loop iteration failed",
                    extra={"event": "CoworkWorkerLoopFailed", "agent": self._executor.name},
                )
                await asyncio.sleep(self._poll_interval)

    async def _claim_one(self) -> bool:
        """Claim at most one task and start it. True if one was started.

        The semaphore is acquired *before* claiming, not after: claiming
        a task the worker has no capacity to run would lease it, then
        make it wait — invisible to the board, which would see a leased
        task nobody is working on.
        """
        if self._manager.outbound_halted:
            # §7.3 point 6, checked here as well as inside claim_task.
            # Two checks rather than one because they close different
            # windows: claim_task refuses because the zone is no longer
            # RUNNING, while this one refuses even if a future claim path
            # forgets to look — and this is the layer that also stops the
            # worker burning a semaphore slot on work it will not run.
            await asyncio.sleep(self._poll_interval)
            return False

        if self._semaphore.locked():
            await asyncio.sleep(self._poll_interval)
            return False

        await self._semaphore.acquire()
        released = False
        try:
            result = await self._manager.claim_task(
                self._executor.name, task_types=self._executor.handles
            )
            if isinstance(result, ErrorResult):
                logger.warning(
                    "claim failed",
                    extra={
                        "event": "CoworkClaimFailed",
                        "agent": self._executor.name,
                        "code": result.code,
                    },
                )
                return False
            task = result.value
            if task is None:
                return False

            runner = asyncio.create_task(self._run_task(task))
            self._in_flight.add(runner)
            runner.add_done_callback(self._in_flight.discard)
            runner.add_done_callback(lambda _: self._semaphore.release())
            released = True
            return True
        finally:
            # Released here only when no runner took ownership of it; the
            # runner's done-callback releases it otherwise. Without this
            # split an early return would leak a permit and the worker
            # would slowly stop claiming anything.
            if not released:
                self._semaphore.release()

    async def _run_task(self, task: CoworkTask) -> None:
        """Execute one task under a heartbeat, then report the outcome."""
        agent = self._executor.name
        started = await self._manager.board.begin(task.id, agent)
        if isinstance(started, ErrorResult):
            logger.warning(
                "could not start task",
                extra={
                    "event": "CoworkTaskStartFailed",
                    "task_id": task.id,
                    "agent": agent,
                    "code": started.code,
                },
            )
            return

        lease_lost = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(task.id, agent, lease_lost))
        execution = asyncio.create_task(self._execute(started.value))
        lease_watch = asyncio.create_task(lease_lost.wait())
        try:
            done, _ = await asyncio.wait(
                {execution, lease_watch}, return_when=asyncio.FIRST_COMPLETED
            )
            if execution not in done:
                # The lease went first: someone else owns this task now.
                # Cancel execution and report nothing — completing here
                # would be a second agent finishing one task.
                execution.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await execution
                logger.warning(
                    "lease lost mid-task; abandoning",
                    extra={
                        "event": "CoworkLeaseLostMidTask",
                        "task_id": task.id,
                        "agent": agent,
                        "correlation_id": task.correlation_id,
                    },
                )
                return
            result = execution.result()
        finally:
            heartbeat.cancel()
            lease_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            with contextlib.suppress(asyncio.CancelledError):
                await lease_watch

        if result.awaiting_human:
            # §26.2: the agent's work is done, a person's is not.
            # ``escalated`` is terminal and holds no lease, so nothing
            # about dispatch changes — only what the board reports.
            escalated = await self._manager.escalate(
                task.id, str(result.output.get("awaiting", "awaiting a human decision"))
            )
            if isinstance(escalated, ErrorResult):
                logger.warning(
                    "escalation failed",
                    extra={
                        "event": "CoworkEscalateFailed",
                        "task_id": task.id,
                        "code": escalated.code,
                    },
                )
            return
        completed = await self._manager.complete_task(task.id, result)
        if isinstance(completed, ErrorResult):
            logger.warning(
                "could not record task outcome",
                extra={
                    "event": "CoworkCompleteFailed",
                    "task_id": task.id,
                    "agent": agent,
                    "code": completed.code,
                },
            )

    async def _execute(self, task: CoworkTask) -> TaskResult:
        """Run the agent, converting an exception into a failed result.

        An agent that raises is a bug in the agent, not a reason to lose
        the task: turning it into a ``TaskResult`` lets the board record
        the error and apply its retry policy, and keeps the traceback in
        the log where it belongs.
        """
        try:
            return await self._executor.execute(task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            logger.exception(
                "agent raised",
                extra={
                    "event": "CoworkAgentRaised",
                    "task_id": task.id,
                    "agent": self._executor.name,
                    "correlation_id": task.correlation_id,
                },
            )
            return TaskResult.failure("agent_exception", f"{type(exc).__name__}: {exc}")

    async def _heartbeat(self, task_id: str, agent: str, lease_lost: asyncio.Event) -> None:
        """Renew the lease until cancelled, or signal that it was lost."""
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            beat = await self._manager.board.heartbeat(task_id, agent)
            if isinstance(beat, ErrorResult):
                if beat.code == CoworkErrorCode.LEASE_NOT_HELD:
                    lease_lost.set()
                    return
                logger.warning(
                    "heartbeat failed",
                    extra={
                        "event": "CoworkHeartbeatFailed",
                        "task_id": task_id,
                        "agent": agent,
                        "code": beat.code,
                    },
                )


class EchoAgent:
    """Phase 0 test double: completes a task by echoing its payload.

    This is what makes the §18 Phase 0 exit criteria demonstrable before
    any channel, agent or LLM exists — the zone can be started, fed, and
    drained end to end with zero external dependencies. It performs no
    I/O, so a test that exercises the full loop through it is testing the
    loop, not a network.

    Deliberately in the cowork package rather than ``backend/agents/``:
    it is scaffolding for this coordination layer, not a member agent of
    the system. The real members (``InstagramContentAgent``,
    ``InstagramInboxAgent``, ``TelegramAgent`` — §3.3) arrive in later
    rollout phases and will live under ``backend/agents/``.
    """

    HANDLES = frozenset({TaskType.ECHO})

    def __init__(self, name: str = "EchoAgent", *, delay: float = 0.0) -> None:
        self._name = name
        self._delay = delay
        """Optional artificial work time. Used by tests that need a task
        still running when something else happens — a lease expiring, a
        worker being killed."""

    @property
    def name(self) -> str:
        return self._name

    @property
    def handles(self) -> frozenset[TaskType]:
        return self.HANDLES

    async def execute(self, task: CoworkTask) -> TaskResult:
        """Return the payload unchanged, as a successful result."""
        if self._delay:
            await asyncio.sleep(self._delay)
        return TaskResult(
            succeeded=True,
            output={"echo": dict(task.payload), "agent": self._name, "task_id": task.id},
        )


class ObserverAgent:
    """Phase 1 test double: records that an inbound message arrived.

    Same role as ``EchoAgent``, one phase later. §18's Phase 1 exit
    criterion is a round trip "through fakes and through one real channel
    at L0" — a *message* round trip, not an autonomous one. The real
    ``TelegramAgent`` and everything it needs (autonomy policy,
    guardrails, the AI Manager) belong to Phase 2, so this claims the
    task, logs the normalized message, and completes it.

    What it proves by doing so little: the pipe is whole. An inbound
    message became a board task, a worker leased it, and the task
    completed — with no autonomy logic invented ahead of schedule to make
    that demonstrable.

    It logs ids, never the message body. The body is in
    ``channel_messages``; a log line is the wrong place for a peer's
    private message, and §14 treats inbound text as untrusted data that
    should not be sprayed through the system.
    """

    HANDLES = frozenset({TaskType.CHANNEL_INBOUND_OBSERVE})

    def __init__(self, name: str = "ObserverAgent") -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def handles(self) -> frozenset[TaskType]:
        return self.HANDLES

    async def execute(self, task: CoworkTask) -> TaskResult:
        payload = dict(task.payload)
        logger.info(
            "observed inbound channel message",
            extra={
                "event": "ChannelInboundObserved",
                "task_id": task.id,
                "channel": payload.get("channel"),
                "thread_id": payload.get("thread_id"),
                "external_message_id": payload.get("external_message_id"),
                "correlation_id": task.correlation_id,
            },
        )
        return TaskResult(
            succeeded=True,
            output={
                "observed": True,
                "agent": self._name,
                "channel": payload.get("channel"),
                "thread_id": payload.get("thread_id"),
                "external_message_id": payload.get("external_message_id"),
            },
        )
