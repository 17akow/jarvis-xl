"""Leases: expiry returns work to the queue, and only the holder may act.

COWORK_ZONE.md §5.2 — "Lease expiry returns the task to ``queued`` — a
crashed agent never wedges the board." This is the property the whole
board design exists to provide, so it is tested against real elapsed
time rather than a patched clock: the lease deadline is a stored
timestamp compared against ``now()`` inside SQL, and a faked clock would
test a different code path than production runs.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.fixtures.cowork_harness import TEST_LEASE_SECONDS, build_zone_config, open_stack

from backend.core.interfaces import TaskSubmission
from backend.core.result import ErrorResult, Ok
from backend.managers.cowork.models import CoworkErrorCode, TaskStatus, TaskType


async def _submit_and_claim(stack, agent: str = "worker-1"):  # type: ignore[no-untyped-def]
    submitted = await stack.board.submit(
        stack.manager.zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
    )
    assert isinstance(submitted, Ok)
    claimed = await stack.board.claim(stack.manager.zone_id, agent)
    assert isinstance(claimed, Ok)
    assert claimed.value is not None
    return claimed.value


class TestLeaseExpiry:
    async def test_expired_lease_returns_the_task_to_queued(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            task = await _submit_and_claim(stack)
            assert task.status is TaskStatus.LEASED

            # Nobody heartbeats. This is the crashed-agent case.
            await asyncio.sleep(TEST_LEASE_SECONDS + 0.2)
            swept = await stack.board.sweep_expired_leases(stack.manager.zone_id)

            assert [t.id for t in swept] == [task.id]
            requeued = await stack.board.get(task.id)
            assert requeued is not None
            assert requeued.status is TaskStatus.QUEUED
            # Lease cleared, so the next claimant starts clean.
            assert requeued.lease_owner is None
            assert requeued.lease_expires_at is None
            # No backoff: nothing failed, a worker just stopped reporting,
            # and the work is still due.
            assert requeued.available_at is None
        finally:
            await stack.close()

    async def test_a_requeued_task_is_claimable_by_a_different_worker(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            task = await _submit_and_claim(stack, "worker-1")
            await asyncio.sleep(TEST_LEASE_SECONDS + 0.2)
            await stack.board.sweep_expired_leases(stack.manager.zone_id)

            reclaimed = await stack.board.claim(stack.manager.zone_id, "worker-2")
            assert isinstance(reclaimed, Ok)
            assert reclaimed.value is not None
            assert reclaimed.value.id == task.id
            assert reclaimed.value.lease_owner == "worker-2"
            # Second pickup, second attempt: the counter increments at
            # claim, so a worker that dies without reporting still burns
            # an attempt and a task cannot cycle forever.
            assert reclaimed.value.attempt_count == 2
        finally:
            await stack.close()

    async def test_expiry_with_no_attempts_left_fails_instead_of_requeueing(
        self, tmp_path: Path
    ) -> None:
        # Otherwise a task that reliably kills whatever claims it is
        # redelivered forever while the board looks busy.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={}, max_attempts=1),
            )
            assert isinstance(submitted, Ok)
            await stack.board.claim(zone_id, "doomed-worker")

            await asyncio.sleep(TEST_LEASE_SECONDS + 0.2)
            swept = await stack.board.sweep_expired_leases(zone_id)

            assert len(swept) == 1
            assert swept[0].status is TaskStatus.FAILED
            assert swept[0].error is not None
            assert swept[0].error["code"] == "lease_expired"
        finally:
            await stack.close()

    async def test_expiry_publishes_a_lease_expired_event_on_the_task_trace(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id,
                TaskSubmission(
                    task_type=TaskType.ECHO, payload={}, correlation_id="trace-lease"
                ),
            )
            assert isinstance(submitted, Ok)
            await stack.board.claim(zone_id, "worker-1")
            await asyncio.sleep(TEST_LEASE_SECONDS + 0.2)
            await stack.board.sweep_expired_leases(zone_id)

            expired = stack.recorder.of_type("cowork.task.lease_expired")
            assert len(expired) == 1
            assert expired[0].payload["previous_owner"] == "worker-1"
            assert expired[0].payload["requeued"] is True
            # The task's own trace, not a fresh id -- §13's requirement
            # that one correlation_id reconstructs the whole chain.
            assert expired[0].correlation_id == "trace-lease"
        finally:
            await stack.close()

    async def test_a_live_lease_is_not_swept(self, tmp_path: Path) -> None:
        # A sweeper that expired live leases would be worse than none.
        stack = await open_stack(
            tmp_path, config=build_zone_config(lease_seconds=60)
        )
        try:
            await _submit_and_claim(stack)
            swept = await stack.board.sweep_expired_leases(stack.manager.zone_id)
            assert swept == ()
        finally:
            await stack.close()


class TestHeartbeat:
    async def test_heartbeat_extends_the_lease_and_prevents_sweeping(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            task = await _submit_and_claim(stack)
            original = task.lease_expires_at
            assert original is not None

            await asyncio.sleep(TEST_LEASE_SECONDS * 0.5)
            beat = await stack.board.heartbeat(task.id, "worker-1")
            assert isinstance(beat, Ok)
            assert beat.value > original

            # Past the ORIGINAL deadline, but the renewal moved it.
            await asyncio.sleep(TEST_LEASE_SECONDS * 0.6)
            assert await stack.board.sweep_expired_leases(stack.manager.zone_id) == ()
            still_held = await stack.board.get(task.id)
            assert still_held is not None
            assert still_held.status is TaskStatus.LEASED
        finally:
            await stack.close()

    async def test_a_non_holder_cannot_heartbeat(self, tmp_path: Path) -> None:
        # Otherwise any worker could keep any task alive, and the lease
        # would stop meaning "mine".
        stack = await open_stack(tmp_path)
        try:
            task = await _submit_and_claim(stack, "worker-1")
            stolen = await stack.board.heartbeat(task.id, "worker-2")
            assert isinstance(stolen, ErrorResult)
            assert stolen.code == CoworkErrorCode.LEASE_NOT_HELD
        finally:
            await stack.close()

    async def test_heartbeat_after_expiry_and_reclaim_reports_lease_lost(
        self, tmp_path: Path
    ) -> None:
        # The signal a live worker uses to abandon work it no longer owns.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            task = await _submit_and_claim(stack, "worker-1")
            await asyncio.sleep(TEST_LEASE_SECONDS + 0.2)
            await stack.board.sweep_expired_leases(zone_id)
            await stack.board.claim(zone_id, "worker-2")

            late = await stack.board.heartbeat(task.id, "worker-1")
            assert isinstance(late, ErrorResult)
            assert late.code == CoworkErrorCode.LEASE_NOT_HELD
        finally:
            await stack.close()

    async def test_a_non_holder_cannot_begin_a_leased_task(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            task = await _submit_and_claim(stack, "worker-1")
            begun = await stack.board.begin(task.id, "worker-2")
            assert isinstance(begun, ErrorResult)
            assert begun.code == CoworkErrorCode.LEASE_NOT_HELD
        finally:
            await stack.close()


class TestClaiming:
    async def test_two_workers_never_receive_the_same_task(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            for _ in range(4):
                await stack.board.submit(
                    zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
                )

            claims = await asyncio.gather(
                *(stack.board.claim(zone_id, f"worker-{i}") for i in range(4))
            )
            ids = [c.value.id for c in claims if isinstance(c, Ok) and c.value is not None]
            assert len(ids) == 4
            assert len(set(ids)) == 4, "a task was leased to more than one worker"
        finally:
            await stack.close()

    async def test_an_empty_board_yields_none_not_an_error(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            claimed = await stack.board.claim(stack.manager.zone_id, "worker-1")
            assert isinstance(claimed, Ok)
            assert claimed.value is None
        finally:
            await stack.close()
