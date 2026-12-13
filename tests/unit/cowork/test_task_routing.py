"""Task-type ownership on the claim path (COWORK_ZONE.md §21.2).

§21.2 defends `CoworkManager` against the charge of being a second
orchestrator on the grounds that it "maps a typed task to the single
agent that statically owns that domain (`DM_REPLY -> InstagramInboxAgent`,
always)". Phases 0 and 1 shipped without that mapping and got away with
it, because their two agents were interchangeable stand-ins.

They are not interchangeable any more. Without the filter the *first idle
worker* claims a task rather than the agent that owns it — and the
failure is silent: an observer claims a reply task, logs it, and marks it
completed. Nobody replies, nothing errors, and the board looks healthy.

These are the tests for that filter.
"""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.cowork_harness import build_zone_config, open_stack

from backend.core.interfaces import CoworkTask, TaskResult, TaskStatus, TaskSubmission, TaskType
from backend.core.result import Ok
from backend.managers.cowork.worker import EchoAgent, ObserverAgent, ZoneWorker


class _RecordingAgent:
    """An agent that records what it was given, and handles one type."""

    def __init__(self, name: str, handles: frozenset[TaskType]) -> None:
        self._name = name
        self._handles = handles
        self.seen: list[TaskType] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def handles(self) -> frozenset[TaskType]:
        return self._handles

    async def execute(self, task: CoworkTask) -> TaskResult:
        self.seen.append(task.task_type)
        return TaskResult(succeeded=True, output={})


class TestTheBoardHonoursTheFilter:
    async def test_a_claim_skips_types_the_caller_does_not_handle(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.CHANNEL_INBOUND_OBSERVE, payload={})
            )

            claimed = await stack.board.claim(
                zone_id, "echo-only", task_types={TaskType.ECHO}
            )

            assert isinstance(claimed, Ok)
            assert claimed.value is None, "claimed a task type it does not handle"
        finally:
            await stack.close()

    async def test_a_claim_takes_a_type_it_does_handle(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.CHANNEL_INBOUND_OBSERVE, payload={})
            )

            claimed = await stack.board.claim(
                zone_id, "observer", task_types={TaskType.CHANNEL_INBOUND_OBSERVE}
            )

            assert isinstance(claimed, Ok)
            assert claimed.value is not None
            assert claimed.value.task_type is TaskType.CHANNEL_INBOUND_OBSERVE
        finally:
            await stack.close()

    async def test_the_filter_does_not_disturb_priority_order(self, tmp_path: Path) -> None:
        """A wanted type behind an unwanted one is still reachable — the
        filter must narrow the candidate set, not truncate the scan."""
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            from backend.core.interfaces import TaskPriority

            await stack.board.submit(
                zone_id,
                TaskSubmission(
                    task_type=TaskType.CHANNEL_INBOUND_OBSERVE,
                    payload={},
                    priority=TaskPriority.CRITICAL,
                ),
            )
            await stack.board.submit(
                zone_id,
                TaskSubmission(
                    task_type=TaskType.ECHO, payload={"wanted": True}, priority=TaskPriority.LOW
                ),
            )

            claimed = await stack.board.claim(zone_id, "echo", task_types={TaskType.ECHO})

            assert isinstance(claimed, Ok)
            assert claimed.value is not None
            assert claimed.value.payload == {"wanted": True}
        finally:
            await stack.close()

    async def test_an_agent_that_handles_nothing_claims_nothing(self, tmp_path: Path) -> None:
        """An empty set is not the same as no filter. Emitting `IN ()`
        would be a syntax error; treating empty as unrestricted would be
        worse, since it silently means the opposite of what was asked."""
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.board.submit(zone_id, TaskSubmission(task_type=TaskType.ECHO, payload={}))

            claimed = await stack.board.claim(zone_id, "idle", task_types=frozenset())

            assert isinstance(claimed, Ok)
            assert claimed.value is None
        finally:
            await stack.close()

    async def test_no_filter_still_claims_anything(self, tmp_path: Path) -> None:
        """The unrestricted path is what a manual drain uses, and every
        pre-existing test relies on it."""
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.board.submit(
                zone_id, TaskSubmission(task_type=TaskType.CHANNEL_INBOUND_OBSERVE, payload={})
            )

            claimed = await stack.board.claim(zone_id, "anyone")

            assert isinstance(claimed, Ok)
            assert claimed.value is not None
        finally:
            await stack.close()


class TestTwoWorkersDoNotStealEachOthersWork:
    async def test_the_observer_cannot_swallow_a_reply_task(self, tmp_path: Path) -> None:
        """The regression this whole change exists for. Before the filter
        an observer claimed the reply, logged it, and completed it — no
        reply, no error, a healthy-looking board."""
        stack = await open_stack(
            tmp_path, config=build_zone_config(members=("ObserverAgent", "Replier"))
        )
        observer = _RecordingAgent("ObserverAgent", ObserverAgent.HANDLES)
        replier = _RecordingAgent("Replier", frozenset({TaskType.TG_REPLY}))
        observer_worker = ZoneWorker(stack.manager, observer, poll_interval=0.02)
        replier_worker = ZoneWorker(stack.manager, replier, poll_interval=0.02)
        try:
            await stack.manager.start()
            # The observer starts first and polls first, so before the
            # filter it would win the race for the reply task.
            await observer_worker.start()
            await replier_worker.start()

            await stack.manager.submit_task(
                TaskSubmission(task_type=TaskType.TG_REPLY, payload={"thread": "t1"})
            )

            import asyncio

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5.0
            while loop.time() < deadline and not replier.seen:
                await asyncio.sleep(0.02)

            assert replier.seen == [TaskType.TG_REPLY]
            assert observer.seen == [], "the observer claimed work it does not own"
        finally:
            await observer_worker.stop()
            await replier_worker.stop()
            await stack.close()

    async def test_each_worker_drains_only_its_own_types(self, tmp_path: Path) -> None:
        stack = await open_stack(
            tmp_path, config=build_zone_config(members=("EchoAgent", "ObserverAgent"))
        )
        echo_worker = ZoneWorker(stack.manager, EchoAgent(), poll_interval=0.02)
        observer_worker = ZoneWorker(stack.manager, ObserverAgent(), poll_interval=0.02)
        try:
            await stack.manager.start()
            await echo_worker.start()
            await observer_worker.start()

            for task_type in (TaskType.ECHO, TaskType.CHANNEL_INBOUND_OBSERVE):
                await stack.manager.submit_task(
                    TaskSubmission(task_type=task_type, payload={})
                )

            import asyncio

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5.0
            while loop.time() < deadline:
                snapshot = await stack.board.snapshot(stack.manager.zone_id)
                if snapshot.depth(TaskStatus.COMPLETED) >= 2:
                    break
                await asyncio.sleep(0.02)

            tasks = await stack.board.list_tasks(stack.manager.zone_id)
            by_type = {task.task_type: task for task in tasks}
            # Asserted on the result rather than lease_owner: the lease is
            # released on completion, so by the time both tasks are done
            # lease_owner is None on both and would prove nothing.
            assert by_type[TaskType.ECHO].result["agent"] == "EchoAgent"
            assert by_type[TaskType.CHANNEL_INBOUND_OBSERVE].result["agent"] == "ObserverAgent"
        finally:
            await echo_worker.stop()
            await observer_worker.stop()
            await stack.close()


class TestAgentsDeclareWhatTheyOwn:
    def test_the_two_test_doubles_own_disjoint_types(self) -> None:
        assert EchoAgent().handles == {TaskType.ECHO}
        assert ObserverAgent().handles == {TaskType.CHANNEL_INBOUND_OBSERVE}
        assert not EchoAgent().handles & ObserverAgent().handles
