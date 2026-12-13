"""Dedupe collapsing, and the retry backoff schedule.

COWORK_ZONE.md §5.2: "``dedupe_key`` is unique per zone; re-delivered
webhooks collapse into the existing task", and "failed -> retry
(backoff) -> queued".
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests.fixtures.cowork_harness import build_zone_config, open_stack

from backend.core.interfaces import TaskSubmission
from backend.core.result import Ok
from backend.managers.cowork.models import (
    RETRY_BASE_SECONDS,
    RETRY_MAX_SECONDS,
    TaskResult,
    TaskStatus,
    TaskType,
    backoff_seconds,
)


class TestDedupe:
    async def test_the_same_key_twice_creates_one_task(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            first = await stack.board.submit(
                zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={"v": 1}, dedupe_key="dm-42"),
            )
            second = await stack.board.submit(
                zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={"v": 2}, dedupe_key="dm-42"),
            )
            assert isinstance(first, Ok)
            assert isinstance(second, Ok)
            assert first.value.id == second.value.id

            snapshot = await stack.board.snapshot(zone_id)
            assert snapshot.total == 1
            # The FIRST submission wins; a redelivery must not silently
            # rewrite the payload of work already queued or running.
            assert second.value.payload == {"v": 1}
        finally:
            await stack.close()

    async def test_a_collapsed_duplicate_publishes_no_second_created_event(
        self, tmp_path: Path
    ) -> None:
        # A timeline showing two "created" events for one task would make
        # the dedupe look broken to anyone reading the UI.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            for _ in range(3):
                await stack.board.submit(
                    zone_id,
                    TaskSubmission(task_type=TaskType.ECHO, payload={}, dedupe_key="same"),
                )
            assert len(stack.recorder.of_type("cowork.task.created")) == 1
        finally:
            await stack.close()

    async def test_concurrent_submissions_of_one_key_still_collapse(
        self, tmp_path: Path
    ) -> None:
        # The check-then-insert race: two redeliveries arriving together
        # must not both find nothing and both insert.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            results = await asyncio.gather(
                *(
                    stack.board.submit(
                        zone_id,
                        TaskSubmission(
                            task_type=TaskType.ECHO, payload={}, dedupe_key="racing"
                        ),
                    )
                    for _ in range(8)
                )
            )
            ids = {r.value.id for r in results if isinstance(r, Ok)}
            assert len(ids) == 1
            assert (await stack.board.snapshot(zone_id)).total == 1
        finally:
            await stack.close()

    async def test_tasks_without_a_key_never_collapse(self, tmp_path: Path) -> None:
        # The unique index is partial; many NULL keys must coexist, or
        # work with no natural idempotency key would be dropped.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            for _ in range(5):
                await stack.board.submit(
                    zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
                )
            assert (await stack.board.snapshot(zone_id)).total == 5
        finally:
            await stack.close()

    async def test_the_same_key_in_different_zones_does_not_collapse(
        self, tmp_path: Path
    ) -> None:
        # §10 scopes uniqueness to (zone_id, dedupe_key): two zones
        # watching two accounts can legitimately see the same vendor id.
        stack = await open_stack(tmp_path)
        try:
            other = await stack.zones.ensure("second-zone")
            a = await stack.board.submit(
                stack.manager.zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={}, dedupe_key="shared"),
            )
            b = await stack.board.submit(
                other.id,
                TaskSubmission(task_type=TaskType.ECHO, payload={}, dedupe_key="shared"),
            )
            assert isinstance(a, Ok)
            assert isinstance(b, Ok)
            assert a.value.id != b.value.id
        finally:
            await stack.close()


class TestBackoffSchedule:
    def test_the_schedule_doubles_from_the_base_and_stops_at_the_ceiling(self) -> None:
        # Written as literals, not derived from the constants under test:
        # a test computing min(BASE * 2**n, MAX) would pass for any
        # implementation of the same wrong formula.
        assert [backoff_seconds(n) for n in range(1, 8)] == [5, 10, 20, 40, 80, 160, 300]

    def test_the_first_attempt_gets_the_base_delay(self) -> None:
        assert backoff_seconds(1) == RETRY_BASE_SECONDS

    def test_a_zero_or_negative_counter_is_treated_as_the_first_attempt(self) -> None:
        assert backoff_seconds(0) == RETRY_BASE_SECONDS
        assert backoff_seconds(-5) == RETRY_BASE_SECONDS

    def test_the_delay_never_exceeds_the_ceiling(self) -> None:
        assert backoff_seconds(50) == RETRY_MAX_SECONDS
        # A pathological counter must not build an enormous integer.
        assert backoff_seconds(10_000) == RETRY_MAX_SECONDS

    def test_the_schedule_is_monotonic(self) -> None:
        delays = [backoff_seconds(n) for n in range(1, 20)]
        assert delays == sorted(delays)


class TestRetryBehaviour:
    async def test_a_failure_with_attempts_left_requeues_behind_a_delay(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={}, max_attempts=3),
            )
            assert isinstance(submitted, Ok)
            task = submitted.value
            await stack.board.claim(zone_id, "worker-1")
            await stack.board.begin(task.id, "worker-1")
            await stack.board.complete(task.id, TaskResult.failure("boom", "it broke"))

            retried = await stack.board.get(task.id)
            assert retried is not None
            assert retried.status is TaskStatus.QUEUED
            assert retried.available_at is not None
            # First failure -> the base delay, give or take scheduling.
            due_in = (retried.available_at - datetime.now(UTC)).total_seconds()
            assert RETRY_BASE_SECONDS - 2 < due_in <= RETRY_BASE_SECONDS
            assert retried.error is not None
            assert retried.error["code"] == "boom"
        finally:
            await stack.close()

    async def test_a_backed_off_task_is_not_claimable_until_its_delay_elapses(
        self, tmp_path: Path
    ) -> None:
        # This is what available_at exists for. Without it the task would
        # be instantly re-claimable and the backoff would be decorative.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={})
            )
            assert isinstance(submitted, Ok)
            task = submitted.value
            await stack.board.claim(zone_id, "worker-1")
            await stack.board.begin(task.id, "worker-1")
            await stack.board.complete(task.id, TaskResult.failure("boom", "x"))

            blocked = await stack.board.claim(zone_id, "worker-2")
            assert isinstance(blocked, Ok)
            assert blocked.value is None, "a backed-off task was claimable immediately"

            # Move the gate into the past; it becomes claimable again.
            await stack.tasks.requeue(
                task.id, available_at=datetime.now(UTC) - timedelta(seconds=1)
            )
            now_claimable = await stack.board.claim(zone_id, "worker-2")
            assert isinstance(now_claimable, Ok)
            assert now_claimable.value is not None
        finally:
            await stack.close()

    async def test_the_last_failure_is_terminal(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={}, max_attempts=1),
            )
            assert isinstance(submitted, Ok)
            task = submitted.value
            await stack.board.claim(zone_id, "worker-1")
            await stack.board.begin(task.id, "worker-1")
            await stack.board.complete(task.id, TaskResult.failure("boom", "final"))

            failed = await stack.board.get(task.id)
            assert failed is not None
            assert failed.status is TaskStatus.FAILED
            assert failed.available_at is None
        finally:
            await stack.close()

    async def test_both_retry_and_final_failure_publish_failed_with_will_retry(
        self, tmp_path: Path
    ) -> None:
        # One event name, distinguished by payload -- a timeline should
        # show every failure, not only the last one.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            submitted = await stack.board.submit(
                zone_id,
                TaskSubmission(task_type=TaskType.ECHO, payload={}, max_attempts=2),
            )
            assert isinstance(submitted, Ok)
            task = submitted.value

            await stack.board.claim(zone_id, "worker-1")
            await stack.board.begin(task.id, "worker-1")
            await stack.board.complete(task.id, TaskResult.failure("boom", "1"))

            await stack.tasks.requeue(task.id, available_at=None)
            await stack.board.claim(zone_id, "worker-1")
            await stack.board.begin(task.id, "worker-1")
            await stack.board.complete(task.id, TaskResult.failure("boom", "2"))

            failures = stack.recorder.of_type("cowork.task.failed")
            assert [e.payload["will_retry"] for e in failures] == [True, False]
            assert failures[0].payload["retry_in_seconds"] == RETRY_BASE_SECONDS
        finally:
            await stack.close()
