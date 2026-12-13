"""Phase 0 exit criteria (COWORK_ZONE.md §18), proven end to end.

Every scenario here runs the real worker loop against a real database
and a real event bus — the only test double is ``EchoAgent``, which
exists precisely so the loop is exercisable with no external dependency.

The §18 exit criteria this covers:

  * the zone starts empty, accepts tasks, and the agent drains them
  * a worker killed mid-task has its lease expire, the task returns to
    ``queued``, and another worker picks it up — nothing lost, nothing
    wedged
  * the board survives a restart
  * one ``dedupe_key`` submitted twice creates one task
  * two workers racing one ``surface_key`` produce exactly one winner
  * any task is traceable end to end by ``correlation_id``

The database is real rather than a Docker Postgres: this project runs
SQLite behind the Database Manager (see migration 5's engine note), and
the docker-compose stack is still an empty placeholder. The properties
under test — atomic claim, unique dedupe, TTL locks — are exercised
against the real engine the application ships with.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tests.fixtures.cowork_harness import (
    CoworkStack,
    build_zone_config,
    expire_lease_now,
    open_stack,
    reopen_stack,
    wait_for_status,
)

from backend.core.interfaces import TaskSubmission
from backend.core.result import ErrorResult, Ok
from backend.managers.cowork.models import CoworkErrorCode, TaskStatus, TaskType
from backend.managers.cowork.worker import EchoAgent, ZoneWorker

pytestmark = pytest.mark.integration


async def _drain(stack: CoworkStack, expected: int, timeout: float = 10.0) -> bool:
    """Wait until ``expected`` tasks have completed, or give up."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        snapshot = await stack.board.snapshot(stack.manager.zone_id)
        if snapshot.depth(TaskStatus.COMPLETED) >= expected:
            return True
        await asyncio.sleep(0.05)
    return False


class TestZoneRunsEmptyAndDrains:
    async def test_a_started_zone_is_empty_and_accepting_work(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            started = await stack.manager.start()
            assert isinstance(started, Ok)

            status = await stack.manager.status()
            assert isinstance(status, Ok)
            assert status.value.board.total == 0
            assert status.value.accepting_work
            assert [m.agent_name for m in status.value.members] == ["EchoAgent"]

            health = await stack.manager.health()
            assert isinstance(health, Ok)
            assert health.value.status == "healthy"
        finally:
            await stack.close()

    async def test_the_echo_agent_drains_submitted_tasks(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            for index in range(5):
                submitted = await stack.manager.submit_task(
                    TaskSubmission(task_type=TaskType.ECHO, payload={"n": index})
                )
                assert isinstance(submitted, Ok)

            await worker.start()
            assert await _drain(stack, expected=5), "the worker did not drain the board"

            completed = await stack.board.list_tasks(
                stack.manager.zone_id, status=TaskStatus.COMPLETED
            )
            assert len(completed) == 5
            # The result is the echoed payload -- the loop really ran the
            # agent rather than just marking rows complete.
            echoed = {task.result["echo"]["n"] for task in completed if task.result}
            assert echoed == {0, 1, 2, 3, 4}
        finally:
            await worker.stop()
            await stack.close()

    async def test_a_paused_zone_queues_work_without_dispatching_it(
        self, tmp_path: Path
    ) -> None:
        # Pausing stops claiming, not queuing: an inbound event during a
        # pause must be recorded, not lost.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            await worker.start()
            await stack.manager.pause("owner asked")

            submitted = await stack.manager.submit_task(
                TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)

            await asyncio.sleep(0.4)
            snapshot = await stack.board.snapshot(stack.manager.zone_id)
            assert snapshot.depth(TaskStatus.QUEUED) == 1
            assert snapshot.depth(TaskStatus.COMPLETED) == 0

            await stack.manager.resume()
            assert await _drain(stack, expected=1)
        finally:
            await worker.stop()
            await stack.close()


class TestWorkerKilledMidTask:
    async def test_a_killed_worker_loses_nothing_and_wedges_nothing(
        self, tmp_path: Path
    ) -> None:
        # §18's third exit criterion, the whole reason leases exist.
        stack = await open_stack(tmp_path)
        try:
            await stack.manager.start()
            submitted = await stack.manager.submit_task(
                TaskSubmission(
                    task_type=TaskType.ECHO, payload={"slow": True}, correlation_id="trace-kill"
                )
            )
            assert isinstance(submitted, Ok)
            task_id = submitted.value.id

            # A worker that will still be mid-execute when it is killed.
            doomed = ZoneWorker(
                stack.manager, EchoAgent("DoomedAgent", delay=30), poll_interval=0.05
            )
            await doomed.start()

            held = False
            for _ in range(60):
                current = await stack.board.get(task_id)
                if current is not None and current.status is TaskStatus.RUNNING:
                    held = True
                    break
                await asyncio.sleep(0.05)
            assert held, "the doomed worker never picked the task up"

            # Kill it: cancel in flight, leaving the lease to lapse.
            # Nothing renews it now, so it expires on its own.
            await doomed.stop(drain=False)

            # The manager runs its own background sweeper, so either it or
            # this explicit call may be the one that moves the task. What
            # matters is where the task ends up, not who moved it.
            assert await wait_for_status(stack, task_id, "queued"), (
                "the lease never expired; the task is wedged"
            )

            requeued = await stack.board.get(task_id)
            assert requeued is not None
            assert requeued.status is TaskStatus.QUEUED
            assert requeued.lease_owner is None

            # A new worker finishes the work. Nothing was lost.
            rescuer = ZoneWorker(stack.manager, EchoAgent("Rescuer"), poll_interval=0.05)
            await rescuer.start()
            try:
                assert await _drain(stack, expected=1), "the rescuer never finished the task"
                finished = await stack.board.get(task_id)
                assert finished is not None
                assert finished.status is TaskStatus.COMPLETED
                assert finished.result is not None
                assert finished.result["agent"] == "Rescuer"
                # The whole chain stayed on one trace across two workers.
                assert finished.correlation_id == "trace-kill"
            finally:
                await rescuer.stop()
        finally:
            await stack.close()

    async def test_a_worker_that_lost_its_lease_does_not_complete_the_task(
        self, tmp_path: Path
    ) -> None:
        # Two agents completing one task is the double-post bug §5.1
        # exists to prevent. The invariant: a worker whose lease was taken
        # away must abandon its work rather than report a result for a
        # task it no longer owns.
        stack = await open_stack(tmp_path)
        try:
            await stack.manager.start()
            submitted = await stack.manager.submit_task(
                TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)
            task_id = submitted.value.id

            # Long enough that it is certainly still executing when its
            # lease is taken away.
            slow = ZoneWorker(stack.manager, EchoAgent("Slow", delay=30), poll_interval=0.05)
            await slow.start()
            try:
                for _ in range(60):
                    current = await stack.board.get(task_id)
                    if current is not None and current.status is TaskStatus.RUNNING:
                        break
                    await asyncio.sleep(0.05)
                assert slow.in_flight == 1

                # Steal it. The lease cannot simply be waited out: this
                # worker is healthy and renews every third of a period,
                # which is the heartbeat doing its job. So the deadline is
                # forced into the past, simulating a heartbeat that stopped
                # landing, and the task is swept back to the queue.
                await expire_lease_now(stack, task_id)
                await stack.manager.sweep_once()
                stolen = await stack.board.claim(stack.manager.zone_id, "Thief")
                assert isinstance(stolen, Ok)
                assert stolen.value is not None
                assert stolen.value.lease_owner == "Thief"

                # The slow worker's next heartbeat reports LEASE_NOT_HELD,
                # and it drops the task instead of finishing it.
                abandoned = False
                for _ in range(60):
                    if slow.in_flight == 0:
                        abandoned = True
                        break
                    await asyncio.sleep(0.05)
                assert abandoned, "the worker kept executing a task it no longer owned"

                # It executed for a fraction of its 30s delay, so a
                # completion here could only have come from the abandoning
                # worker reporting a result it had no right to report.
                assert stack.recorder.of_type("cowork.task.completed") == []
            finally:
                await slow.stop(drain=False)
        finally:
            await stack.close()


class TestRestartSurvival:
    async def test_the_board_and_zone_state_survive_a_restart(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            for index in range(3):
                await stack.manager.submit_task(
                    TaskSubmission(task_type=TaskType.ECHO, payload={"n": index})
                )
            await worker.start()
            assert await _drain(stack, expected=3)
            await worker.stop()

            # One queued task left behind, to prove pending work survives
            # too rather than only finished rows.
            pending = await stack.manager.submit_task(
                TaskSubmission(task_type=TaskType.ECHO, payload={}, dedupe_key="survivor")
            )
            assert isinstance(pending, Ok)
            zone_id = stack.manager.zone_id

            restarted = await reopen_stack(stack)
            stack = restarted
            try:
                assert restarted.manager.zone_id == zone_id, "a new zone row was created"
                snapshot = await restarted.board.snapshot(zone_id)
                assert snapshot.depth(TaskStatus.COMPLETED) == 3
                assert snapshot.depth(TaskStatus.QUEUED) == 1

                # A fresh worker in the new process picks up the survivor.
                revived = ZoneWorker(
                    restarted.manager, EchoAgent(), poll_interval=0.05
                )
                await restarted.manager.resume_after_restart()
                await revived.start()
                try:
                    assert await _drain(restarted, expected=4)
                finally:
                    await revived.stop()
            finally:
                pass
        finally:
            await stack.close()

    async def test_a_paused_zone_comes_back_paused_with_its_reason(
        self, tmp_path: Path
    ) -> None:
        # §7.3 item 6: a restart must not silently resume autonomy.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        try:
            await stack.manager.start()
            await stack.manager.pause("owner is asleep")

            restarted = await reopen_stack(stack)
            stack = restarted
            status = await restarted.manager.status()
            assert isinstance(status, Ok)
            assert status.value.state.status.value == "paused"
            assert status.value.state.paused_reason == "owner is asleep"
            assert not status.value.accepting_work
        finally:
            await stack.close()


class TestDedupeAcrossTheFullPath:
    async def test_one_dedupe_key_submitted_twice_creates_one_task(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            await worker.start()

            first = await stack.manager.submit_task(
                TaskSubmission(
                    task_type=TaskType.ECHO, payload={}, dedupe_key="vendor-message-1"
                )
            )
            second = await stack.manager.submit_task(
                TaskSubmission(
                    task_type=TaskType.ECHO, payload={}, dedupe_key="vendor-message-1"
                )
            )
            assert isinstance(first, Ok)
            assert isinstance(second, Ok)
            assert first.value.id == second.value.id

            assert await _drain(stack, expected=1)
            await asyncio.sleep(0.3)
            snapshot = await stack.board.snapshot(stack.manager.zone_id)
            assert snapshot.total == 1, "a redelivered webhook produced a second task"
        finally:
            await worker.stop()
            await stack.close()


class TestSurfaceLockRace:
    async def test_two_agents_racing_one_surface_produce_one_winner(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        try:
            await stack.manager.start()
            zone_id = stack.manager.zone_id

            results = await asyncio.gather(
                *(
                    stack.manager.locks.acquire(
                        "ig:account:publish", zone_id=zone_id, agent_id=f"agent-{i}"
                    )
                    for i in range(6)
                )
            )
            winners = [r for r in results if isinstance(r, Ok)]
            losers = [r for r in results if isinstance(r, ErrorResult)]

            assert len(winners) == 1
            assert len(losers) == 5
            assert all(loser.code == CoworkErrorCode.SURFACE_BUSY for loser in losers)

            # The winner shows up in the zone's observable status.
            status = await stack.manager.status()
            assert isinstance(status, Ok)
            assert [lock.surface_key for lock in status.value.held_locks] == [
                "ig:account:publish"
            ]
        finally:
            await stack.close()


class TestTraceability:
    async def test_one_correlation_id_reconstructs_the_whole_chain(
        self, tmp_path: Path
    ) -> None:
        # §13: given any task, correlation_id must reconstruct trigger ->
        # task -> ... -> outcome.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            submitted = await stack.manager.submit_task(
                TaskSubmission(
                    task_type=TaskType.ECHO, payload={}, correlation_id="trace-end-to-end"
                )
            )
            assert isinstance(submitted, Ok)
            await worker.start()
            assert await _drain(stack, expected=1)
            await asyncio.sleep(0.2)

            chain = [
                event
                for event in stack.recorder.events
                if event.correlation_id == "trace-end-to-end"
            ]
            assert [event.event_type for event in chain] == [
                "cowork.task.created",
                "cowork.task.claimed",
                "cowork.task.completed",
            ]
            # The stored task agrees with its events.
            assert submitted.value.correlation_id == "trace-end-to-end"
            assert all(event.trace_id for event in chain)
        finally:
            await worker.stop()
            await stack.close()

    async def test_task_payloads_never_appear_in_event_payloads(
        self, tmp_path: Path
    ) -> None:
        # §9/§23: no secrets in payloads. A task payload is arbitrary
        # caller-supplied data -- a DM body once channels exist.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=30))
        worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            secret = "sk-do-not-publish-this-value"
            await stack.manager.submit_task(
                TaskSubmission(task_type=TaskType.ECHO, payload={"token": secret})
            )
            await worker.start()
            assert await _drain(stack, expected=1)
            await asyncio.sleep(0.2)

            for event in stack.recorder.events:
                assert secret not in repr(event.payload)
        finally:
            await worker.stop()
            await stack.close()


class TestConcurrencyBound:
    async def test_a_worker_holds_no_more_than_its_semaphore_allows(
        self, tmp_path: Path
    ) -> None:
        # §12's bounded semaphore. Over-claiming would leave leased tasks
        # nobody is actually working on.
        stack = await open_stack(
            tmp_path, config=build_zone_config(lease_seconds=30, worker_concurrency=2)
        )
        worker = ZoneWorker(
            stack.manager, EchoAgent(delay=0.6), concurrency=2, poll_interval=0.02
        )
        try:
            await stack.manager.start()
            for _ in range(8):
                await stack.manager.submit_task(
                    TaskSubmission(task_type=TaskType.ECHO, payload={})
                )
            await worker.start()

            peak = 0
            for _ in range(40):
                snapshot = await stack.board.snapshot(stack.manager.zone_id)
                active = snapshot.depth(TaskStatus.LEASED) + snapshot.depth(TaskStatus.RUNNING)
                peak = max(peak, active)
                await asyncio.sleep(0.05)

            assert peak <= 2, f"worker held {peak} tasks with a concurrency of 2"
            assert await _drain(stack, expected=8, timeout=15.0)
        finally:
            await worker.stop()
            await stack.close()
