"""Workflow Manager (Phase 5) — the public interface + internal scheduler
for UNATTENDED automation, and the authorization model that makes running
without a human present safe.

WORKFLOW_ENGINE.md §5: this manager receives requests, validates
definitions, AUTHORIZES execution, forwards execution, and returns status.
§1: it decides HOW an approved workflow executes, never WHAT should happen.

**The core problem this phase exists to solve.** Every phase before this
assumed a human was present for every privileged action — someone to type
``/tool`` or click "approve". A scheduled workflow fires at 3am with nobody
watching. The whole model here is built around that:

  * **Automation grants NO new authority.** A workflow step is a
    pre-declared call onto an EXISTING ``(tool, operation)``; at run time it
    goes through the SAME ``ToolManager.invoke`` a human ``/tool`` uses —
    same Policy Engine, same hard blocklist, same command allowlist, same
    never-push-to-main, same HMAC audit. There is exactly ONE execution
    path; a scheduled action cannot skip governance because there is no
    second path to skip it through. (Reuses the Phase 2E invariant: a new
    way to PROPOSE, never a new authority.)

  * **Unattended ⇒ fail secure ⇒ L0/L1 only.** A scheduled run is invoked
    with NO approval callback, so the existing ``_await_approval(None) ->
    False`` path (``tool_manager.py``) auto-denies every L2/L3 action. An
    unattended workflow can therefore only ever perform read-only /
    reversible actions on its own; a destructive step is refused and
    surfaced as a notification, never silently performed. No schedule can
    turn a DENY into an ALLOW — the same rule as Phase 2D's session grant.

  * **Approval is bound to the DEFINITION, not the workflow.** Approving a
    workflow binds ``approved_hash`` to the hash of its current
    trigger+steps+ceilings. Every run re-derives the hash and refuses if it
    no longer matches — so an edit after approval voids the approval until
    re-approved (WORKFLOW_ENGINE.md §17). Approving once is NOT approving
    every future run: each run is still individually governed, individually
    bounded, individually audited.

  * **Runs are BOUNDED and failures are VISIBLE.** Each run has hard
    ceilings (action count, wall-clock, token cost — the same three-way
    bound as Phase 2D ``GrantCeilings``); a runaway stops itself. Every
    unattended run brackets its per-step audit entries with a WorkflowManager
    start/end entry under a per-run correlation id, so the owner can
    reconstruct "what ran while I was asleep" from the audit log alone. A
    refused/failed/ceiling-stopped run writes a VISIBLE notification (silence
    is a bug).

**Deviation from docs, flagged:** WORKFLOW_ENGINE.md §1/§16/§33 name n8n as
the executor; this ships an internal scheduler instead (see the Phase 5
note on ``IWorkflow`` in ``backend/core/interfaces.py``). No new service, no
credential store outside the hard blocklist, no governance-bypassing
execution path.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from backend.core.interfaces import (
    IManager,
    IWorkflow,
    NotificationKind,
    RunCeilings,
    RunStatus,
    RunTrigger,
    ToolApprovalCallback,
    TriggerKind,
    Workflow,
    WorkflowDefinition,
    WorkflowNotification,
    WorkflowRun,
    WorkflowStep,
    WorkflowTrigger,
)
from backend.core.logging import reset_correlation_id, set_correlation_id
from backend.managers.database import DatabaseManager
from backend.managers.tool_manager import ToolManager
from backend.security.audit import AuditEntry, AuditLog

logger = logging.getLogger(__name__)

# How often the scheduler wakes to look for due workflows. 30s is plenty
# for personal automations (nightly re-index, periodic tests); a due job
# fires within a tick of its scheduled time. Injectable for tests.
_DEFAULT_TICK_SECONDS = 30.0

_HHMM_LEN = 5
_MINUTES_PER_HOUR = 60
_HOURS_PER_DAY = 24
_SECONDS_PER_DAY = 86_400


class WorkflowError(Exception):
    """Base for workflow-manager refusals."""


class WorkflowValidationError(WorkflowError):
    """A definition failed validation (bad trigger, unknown tool, empty
    steps, non-positive ceiling). Raised at creation/update — fail early.
    """


class WorkflowNotFoundError(WorkflowError):
    """No workflow with the given id."""


class WorkflowNotApprovedError(WorkflowError):
    """A run was requested for a workflow whose current definition is not
    the one the owner approved (never approved, or edited since).
    """


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Definition (de)serialization + the approval hash
# ---------------------------------------------------------------------------


def _trigger_to_dict(trigger: WorkflowTrigger) -> dict[str, Any]:
    return {
        "kind": trigger.kind.value,
        "interval_seconds": trigger.interval_seconds,
        "daily_at": trigger.daily_at,
    }


def _step_to_dict(step: WorkflowStep) -> dict[str, Any]:
    return {"tool": step.tool, "operation": step.operation, "arguments": step.arguments}


def _definition_to_json(definition: WorkflowDefinition) -> str:
    return json.dumps(
        {
            "name": definition.name,
            "description": definition.description,
            "trigger": _trigger_to_dict(definition.trigger),
            "steps": [_step_to_dict(s) for s in definition.steps],
            "ceilings": {
                "max_actions": definition.ceilings.max_actions,
                "wall_clock_seconds": definition.ceilings.wall_clock_seconds,
                "max_tokens": definition.ceilings.max_tokens,
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _definition_from_json(raw: str) -> WorkflowDefinition:
    data = json.loads(raw)
    trig = data["trigger"]
    ceil = data["ceilings"]
    return WorkflowDefinition(
        name=str(data["name"]),
        description=str(data["description"]),
        trigger=WorkflowTrigger(
            kind=TriggerKind(trig["kind"]),
            interval_seconds=trig.get("interval_seconds"),
            daily_at=trig.get("daily_at"),
        ),
        steps=tuple(
            WorkflowStep(
                tool=str(s["tool"]),
                operation=str(s["operation"]),
                arguments=dict(s["arguments"]),
            )
            for s in data["steps"]
        ),
        ceilings=RunCeilings(
            max_actions=int(ceil["max_actions"]),
            wall_clock_seconds=float(ceil["wall_clock_seconds"]),
            max_tokens=int(ceil["max_tokens"]),
        ),
    )


def _definition_hash(definition: WorkflowDefinition) -> str:
    """sha256 over ONLY the fields that determine what/when runs —
    trigger + steps + ceilings. Name and description are cosmetic and
    deliberately excluded: renaming a workflow must not void its approval,
    but changing a step, a target argument, the schedule, or a ceiling
    MUST (WORKFLOW_ENGINE.md §17 — a changed definition needs re-approval).
    """
    payload = json.dumps(
        {
            "trigger": _trigger_to_dict(definition.trigger),
            "steps": [_step_to_dict(s) for s in definition.steps],
            "ceilings": {
                "max_actions": definition.ceilings.max_actions,
                "wall_clock_seconds": definition.ceilings.wall_clock_seconds,
                "max_tokens": definition.ceilings.max_tokens,
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _compute_next_run(trigger: WorkflowTrigger, *, now: float) -> float | None:
    """The next epoch time this trigger should fire, strictly after ``now``
    (or ``None`` for a manual trigger). Computed FORWARD from ``now`` so a
    run missed while the app was offline is not backfilled N times — the
    schedule simply resumes at its next cadence (sensible for personal
    automation; documented in the report).
    """
    if trigger.kind is TriggerKind.MANUAL:
        return None
    if trigger.kind is TriggerKind.INTERVAL:
        assert trigger.interval_seconds is not None  # guaranteed by validation
        return now + float(trigger.interval_seconds)
    # DAILY: next occurrence of HH:MM UTC strictly after now.
    assert trigger.daily_at is not None  # guaranteed by validation
    hour, minute = _parse_hhmm(trigger.daily_at)
    current = datetime.fromtimestamp(now, UTC)
    candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    candidate_ts = candidate.timestamp()
    if candidate_ts <= now:
        candidate_ts += _SECONDS_PER_DAY
    return candidate_ts


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour_str, _, minute_str = value.partition(":")
    return int(hour_str), int(minute_str)


class _RunLimiter:
    """Enforces one run's three ceilings, the same shape as Phase 2D's
    ``GrantStore.authorize_action``: check BEFORE each step (fail closed),
    consume AFTER. Any breach ends the run. The clock is injectable so the
    wall-clock ceiling is deterministically testable.
    """

    def __init__(self, ceilings: RunCeilings, *, monotonic: Any = time.monotonic) -> None:
        self._ceilings = ceilings
        self._monotonic = monotonic
        self._started = monotonic()
        self._actions_used = 0
        self._tokens_used = 0

    def check(self, *, cost_tokens: int = 0) -> str | None:
        """Return a reason string if a ceiling would be breached by taking
        the next step, else ``None`` (clear to proceed).
        """
        if (self._monotonic() - self._started) > self._ceilings.wall_clock_seconds:
            return "wall-clock ceiling exceeded"
        if self._actions_used >= self._ceilings.max_actions:
            return "action-count ceiling exceeded"
        if (self._tokens_used + cost_tokens) > self._ceilings.max_tokens:
            return "token/cost ceiling exceeded"
        return None

    def consume(self, *, cost_tokens: int = 0) -> None:
        self._actions_used += 1
        self._tokens_used += max(0, cost_tokens)


class WorkflowManager(IWorkflow, IManager):
    """Owns workflow definitions, their approval state, the persisted
    schedule, and the async scheduler loop. The ONLY component that drives
    the scheduler and that turns a workflow step into execution — and it
    does so exclusively through the injected ``ToolManager`` (never a tool
    directly), so every scheduled action is governed identically to a
    manual one.
    """

    def __init__(
        self,
        database: DatabaseManager,
        tool_manager: ToolManager,
        audit_log: AuditLog,
        *,
        tick_seconds: float = _DEFAULT_TICK_SECONDS,
    ) -> None:
        self._db = database
        self._tools = tool_manager
        self._audit = audit_log
        self._tick_seconds = tick_seconds
        self._stopping = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        # Ids currently executing — prevents a scheduler tick and a manual
        # run (or two ticks) from double-running the same workflow.
        self._running: set[str] = set()

    # ------------------------------------------------------------------
    # IManager lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        # DB is initialized by the registry before this manager (bootstrap
        # registration order). Recompute next_run_at FORWARD for runnable
        # scheduled workflows whose stored time is missing or already past
        # (missed while offline) so the cadence resumes without a backfill
        # storm.
        now = time.time()
        for workflow in await self.list_workflows():
            if not workflow.is_runnable or workflow.definition.trigger.kind is TriggerKind.MANUAL:
                continue
            if workflow.next_run_at is None or workflow.next_run_at <= now:
                nxt = _compute_next_run(workflow.definition.trigger, now=now)
                await self._db.execute(
                    "UPDATE workflows SET next_run_at = ? WHERE id = ?", (nxt, workflow.id)
                )
        self._stopping.clear()
        self._loop_task = asyncio.create_task(self._scheduler_loop())
        logger.info("workflow scheduler started", extra={"event": "WorkflowSchedulerStarted"})

    async def shutdown(self) -> None:
        self._stopping.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

    async def health(self) -> dict[str, Any]:
        try:
            total = await self._db.fetch_one("SELECT COUNT(*) AS n FROM workflows")
            pending = await self._db.fetch_one(
                "SELECT COUNT(*) AS n FROM workflow_notifications WHERE acknowledged = 0"
            )
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return {"status": "unhealthy", "error": str(exc)}
        running = self._loop_task is not None and not self._loop_task.done()
        return {
            "status": "healthy" if running else "degraded",
            "scheduler_running": running,
            "workflows": int(total["n"]) if total else 0,
            "pending_notifications": int(pending["n"]) if pending else 0,
        }

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        total = await self._db.fetch_one("SELECT COUNT(*) AS n FROM workflows")
        return {"total_workflows": int(total["n"]) if total else 0}

    # ------------------------------------------------------------------
    # Definition management
    # ------------------------------------------------------------------

    async def create_workflow(self, definition: WorkflowDefinition) -> Workflow:
        self._validate_definition(definition)
        workflow_id = str(uuid.uuid4())
        now = _now_iso()
        await self._db.execute(
            "INSERT INTO workflows "
            "(id, name, description, definition, definition_hash, approved_hash, "
            "enabled, next_run_at, last_run_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, NULL, 1, NULL, NULL, ?, ?)",
            (
                workflow_id,
                definition.name,
                definition.description,
                _definition_to_json(definition),
                _definition_hash(definition),
                now,
                now,
            ),
        )
        self._audit_workflow("create", workflow_id, definition.name, "pending approval")
        created = await self.get_workflow(workflow_id)
        assert created is not None
        return created

    async def approve_workflow(self, workflow_id: str) -> Workflow:
        workflow = await self._require(workflow_id)
        next_run = _compute_next_run(workflow.definition.trigger, now=time.time())
        await self._db.execute(
            "UPDATE workflows SET approved_hash = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
            (workflow.definition_hash, next_run, _now_iso(), workflow_id),
        )
        self._audit_workflow(
            "approve", workflow_id, workflow.definition.name, "approved current definition"
        )
        approved = await self.get_workflow(workflow_id)
        assert approved is not None
        return approved

    async def update_workflow(self, workflow_id: str, definition: WorkflowDefinition) -> Workflow:
        await self._require(workflow_id)
        self._validate_definition(definition)
        new_hash = _definition_hash(definition)
        # approved_hash is left UNCHANGED. If it no longer equals the new
        # definition_hash, `Workflow.is_runnable` becomes False and the
        # workflow is `needs_reapproval` — the edit voided the approval.
        await self._db.execute(
            "UPDATE workflows SET name = ?, description = ?, definition = ?, "
            "definition_hash = ?, updated_at = ? WHERE id = ?",
            (
                definition.name,
                definition.description,
                _definition_to_json(definition),
                new_hash,
                _now_iso(),
                workflow_id,
            ),
        )
        self._audit_workflow(
            "update", workflow_id, definition.name, "definition changed — approval voided"
        )
        updated = await self.get_workflow(workflow_id)
        assert updated is not None
        return updated

    async def set_enabled(self, workflow_id: str, enabled: bool) -> Workflow:
        await self._require(workflow_id)
        await self._db.execute(
            "UPDATE workflows SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, _now_iso(), workflow_id),
        )
        result = await self.get_workflow(workflow_id)
        assert result is not None
        return result

    async def get_workflow(self, workflow_id: str) -> Workflow | None:
        row = await self._db.fetch_one("SELECT * FROM workflows WHERE id = ?", (workflow_id,))
        return _row_to_workflow(row) if row is not None else None

    async def list_workflows(self) -> list[Workflow]:
        rows = await self._db.fetch_all("SELECT * FROM workflows ORDER BY created_at")
        return [_row_to_workflow(r) for r in rows]

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def run_now(
        self, workflow_id: str, *, approval_callback: ToolApprovalCallback | None = None
    ) -> WorkflowRun:
        workflow = await self._require(workflow_id)
        # A manual run may proceed on an approved, unchanged definition even
        # if scheduling is disabled — but never on an unapproved/edited one.
        if workflow.approved_hash is None or workflow.approved_hash != workflow.definition_hash:
            raise WorkflowNotApprovedError(
                f"Workflow {workflow_id!r} is not approved for its current definition."
            )
        return await self._execute_run(
            workflow, trigger="manual", approval_callback=approval_callback
        )

    async def tick(self, *, now: float | None = None) -> list[WorkflowRun]:
        """Run every workflow whose schedule is due at ``now`` (defaults to
        wall-clock). Called by the scheduler loop each tick; also called
        directly by tests for deterministic scheduling without waiting.
        """
        current = time.time() if now is None else now
        runs: list[WorkflowRun] = []
        for workflow in await self.list_workflows():
            trigger = workflow.definition.trigger
            if trigger.kind is TriggerKind.MANUAL:
                continue
            if workflow.next_run_at is None or workflow.next_run_at > current:
                continue
            if workflow.id in self._running:
                continue
            # Due, but the definition was edited and not re-approved: skip
            # the run, tell the owner (VISIBLE — not a silent no-op), and
            # advance the schedule so it doesn't re-notify every tick.
            if not workflow.is_runnable:
                if workflow.status == "needs_reapproval":
                    await self._notify(
                        workflow.id,
                        None,
                        "needs_reapproval",
                        f"Scheduled run skipped: {workflow.definition.name!r} was edited "
                        "and needs re-approval before it will run again.",
                    )
                await self._advance_schedule(workflow, now=current)
                continue
            runs.append(await self._execute_run(workflow, trigger="scheduled", now=current))
        return runs

    async def _execute_run(
        self,
        workflow: Workflow,
        *,
        trigger: RunTrigger,
        approval_callback: ToolApprovalCallback | None = None,
        now: float | None = None,
    ) -> WorkflowRun:
        attended = approval_callback is not None
        advance_now = time.time() if now is None else now
        run_id = str(uuid.uuid4())
        correlation_id = f"wfrun-{run_id}"
        # Bind the per-run correlation id so EVERY per-step Tool Manager audit
        # entry carries it — the thread that lets the owner reconstruct one
        # whole overnight run from the audit log.
        token = set_correlation_id(correlation_id)
        self._running.add(workflow.id)
        started = _now_iso()
        marker = "unattended" if not attended else "attended"
        await self._db.execute(
            "INSERT INTO workflow_runs "
            "(id, workflow_id, trigger, attended, status, started_at, finished_at, "
            "actions_attempted, actions_succeeded, reason, correlation_id) "
            "VALUES (?, ?, ?, ?, 'running', ?, NULL, 0, 0, '', ?)",
            (run_id, workflow.id, trigger, 1 if attended else 0, started, correlation_id),
        )
        self._audit_run(
            "run.start",
            "allow",
            "success",
            workflow.definition.name,
            f"{trigger} run starting ({marker}); {len(workflow.definition.steps)} step(s)",
        )

        limiter = _RunLimiter(workflow.definition.ceilings)
        attempted = 0
        succeeded = 0
        status: RunStatus = "completed"
        reason = "all steps completed"
        try:
            for index, step in enumerate(workflow.definition.steps):
                breach = limiter.check()
                if breach is not None:
                    status = "stopped_ceiling"
                    reason = f"stopped at step {index + 1}: {breach}"
                    await self._notify(workflow.id, run_id, "ceiling", reason)
                    break
                attempted += 1
                envelope = await self._tools.invoke(
                    step.tool,
                    step.operation,
                    step.arguments,
                    approval_callback=approval_callback,
                )
                limiter.consume()
                if envelope.get("status") == "success":
                    succeeded += 1
                    continue
                # A step was refused or failed: stop the run (fail secure —
                # do not cascade into later steps that may assume it ran) and
                # surface it VISIBLY.
                error = envelope.get("error", {})
                err_type = str(error.get("type", "Error"))
                err_msg = str(error.get("message", "step failed"))
                refused = err_type == "PermissionError"
                status = "refused" if refused else "failed"
                kind: NotificationKind = "refused" if refused else "failed"
                reason = f"step {index + 1} ({step.tool}/{step.operation}): {err_msg}"
                await self._notify(workflow.id, run_id, kind, reason)
                break
        finally:
            finished = _now_iso()
            await self._db.execute(
                "UPDATE workflow_runs SET status = ?, finished_at = ?, "
                "actions_attempted = ?, actions_succeeded = ?, reason = ? WHERE id = ?",
                (status, finished, attempted, succeeded, reason, run_id),
            )
            await self._advance_schedule(workflow, now=advance_now, ran_at=finished)
            self._audit_run(
                "run.end",
                "allow" if status == "completed" else "denied",
                "success" if status == "completed" else "refused",
                workflow.definition.name,
                f"{trigger} run {status} ({marker}): {reason} "
                f"[{succeeded}/{attempted} succeeded]",
            )
            self._running.discard(workflow.id)
            reset_correlation_id(token)

        return WorkflowRun(
            id=run_id,
            workflow_id=workflow.id,
            trigger=trigger,
            attended=attended,
            status=status,
            started_at=started,
            finished_at=finished,
            actions_attempted=attempted,
            actions_succeeded=succeeded,
            reason=reason,
            correlation_id=correlation_id,
        )

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------

    async def pending_notifications(self) -> list[WorkflowNotification]:
        rows = await self._db.fetch_all(
            "SELECT * FROM workflow_notifications WHERE acknowledged = 0 "
            "ORDER BY created_at DESC"
        )
        return [_row_to_notification(r) for r in rows]

    async def acknowledge_notification(self, notification_id: str) -> None:
        await self._db.execute(
            "UPDATE workflow_notifications SET acknowledged = 1 WHERE id = ?",
            (notification_id,),
        )

    async def _notify(
        self, workflow_id: str, run_id: str | None, kind: NotificationKind, message: str
    ) -> None:
        await self._db.execute(
            "INSERT INTO workflow_notifications "
            "(id, workflow_id, run_id, kind, message, created_at, acknowledged) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (str(uuid.uuid4()), workflow_id, run_id, kind, message, _now_iso()),
        )
        logger.warning(
            "workflow needs owner attention",
            extra={"event": "WorkflowNotification", "workflow_id": workflow_id, "kind": kind},
        )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    async def _scheduler_loop(self) -> None:
        """Wake every ``tick_seconds`` and run whatever is due. A single
        task runs workflows sequentially (fine for a personal single-user
        scheduler); ``shutdown`` wakes it immediately via the stop event.
        """
        while not self._stopping.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - a bad run must never kill the loop
                logger.exception(
                    "workflow scheduler tick failed",
                    extra={"event": "WorkflowSchedulerTickFailed"},
                )
            # Sleep a tick, but wake immediately on shutdown. Cancellation
            # from shutdown() propagates out naturally and ends the loop.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._tick_seconds)

    async def _advance_schedule(
        self, workflow: Workflow, *, now: float, ran_at: str | None = None
    ) -> None:
        next_run = _compute_next_run(workflow.definition.trigger, now=now)
        if ran_at is not None:
            await self._db.execute(
                "UPDATE workflows SET next_run_at = ?, last_run_at = ? WHERE id = ?",
                (next_run, ran_at, workflow.id),
            )
        else:
            await self._db.execute(
                "UPDATE workflows SET next_run_at = ? WHERE id = ?", (next_run, workflow.id)
            )

    async def _require(self, workflow_id: str) -> Workflow:
        workflow = await self.get_workflow(workflow_id)
        if workflow is None:
            raise WorkflowNotFoundError(f"No workflow with id {workflow_id!r}.")
        return workflow

    def _validate_definition(self, definition: WorkflowDefinition) -> None:
        if not definition.name.strip():
            raise WorkflowValidationError("A workflow needs a non-empty name.")
        if not definition.steps:
            raise WorkflowValidationError("A workflow needs at least one step.")
        for index, step in enumerate(definition.steps):
            if not step.tool.strip() or not step.operation.strip():
                raise WorkflowValidationError(
                    f"Step {index + 1} needs a non-empty tool and operation."
                )
            if not isinstance(step.arguments, dict):
                raise WorkflowValidationError(f"Step {index + 1} arguments must be an object.")
            if not self._tools.is_registered(step.tool):
                raise WorkflowValidationError(
                    f"Step {index + 1} names an unknown tool {step.tool!r}."
                )
        self._validate_trigger(definition.trigger)
        self._validate_ceilings(definition.ceilings)

    def _validate_trigger(self, trigger: WorkflowTrigger) -> None:
        if trigger.kind is TriggerKind.INTERVAL:
            if trigger.interval_seconds is None or trigger.interval_seconds <= 0:
                raise WorkflowValidationError("An interval trigger needs interval_seconds > 0.")
        elif trigger.kind is TriggerKind.DAILY and not _is_valid_hhmm(trigger.daily_at):
            raise WorkflowValidationError("A daily trigger needs daily_at as 'HH:MM' (24h, UTC).")

    def _validate_ceilings(self, ceilings: RunCeilings) -> None:
        if ceilings.max_actions <= 0:
            raise WorkflowValidationError("max_actions must be > 0.")
        if ceilings.wall_clock_seconds <= 0:
            raise WorkflowValidationError("wall_clock_seconds must be > 0.")
        if ceilings.max_tokens < 0:
            raise WorkflowValidationError("max_tokens must be >= 0.")

    def _audit_workflow(self, operation: str, workflow_id: str, name: str, reason: str) -> None:
        self._audit.record(
            AuditEntry(
                tool="workflow",
                operation=operation,
                decision="allow",
                outcome="success",
                target=f"[{name}]",
                reason=f"{reason} (id={workflow_id})",
                duration_ms=0.0,
                permissions=("workflow.manage",),
                component="WorkflowManager",
            )
        )

    def _audit_run(
        self, operation: str, decision: Any, outcome: Any, name: str, reason: str
    ) -> None:
        self._audit.record(
            AuditEntry(
                tool="workflow",
                operation=operation,
                decision=decision,
                outcome=outcome,
                target=f"[{name}]",
                reason=reason,
                duration_ms=0.0,
                permissions=("workflow.run",),
                component="WorkflowManager",
            )
        )


def _row_to_workflow(row: dict[str, Any]) -> Workflow:
    return Workflow(
        id=str(row["id"]),
        definition=_definition_from_json(str(row["definition"])),
        definition_hash=str(row["definition_hash"]),
        approved_hash=str(row["approved_hash"]) if row["approved_hash"] is not None else None,
        enabled=bool(row["enabled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        last_run_at=str(row["last_run_at"]) if row["last_run_at"] is not None else None,
        next_run_at=float(row["next_run_at"]) if row["next_run_at"] is not None else None,
    )


def _row_to_notification(row: dict[str, Any]) -> WorkflowNotification:
    return WorkflowNotification(
        id=str(row["id"]),
        workflow_id=str(row["workflow_id"]),
        run_id=str(row["run_id"]) if row["run_id"] is not None else None,
        kind=row["kind"],
        message=str(row["message"]),
        created_at=str(row["created_at"]),
        acknowledged=bool(row["acknowledged"]),
    )


def _is_valid_hhmm(value: str | None) -> bool:
    if value is None or len(value) != _HHMM_LEN or value[2] != ":":
        return False
    try:
        hour, minute = _parse_hhmm(value)
    except ValueError:
        return False
    return 0 <= hour < _HOURS_PER_DAY and 0 <= minute < _MINUTES_PER_HOUR
