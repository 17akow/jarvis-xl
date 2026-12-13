"""Phase 1 exit criteria (COWORK_ZONE.md §18), proven end to end.

The full path with zero real API calls: a payload arrives, becomes a
recorded message, becomes a board task, is claimed by a real worker
running ``ObserverAgent``, completes, and a reply goes back out through
the same governed layer.

Real database, real repositories, real board, real worker loop, real
event bus. The only double is the vendor — ``FakeChannelAdapter`` — which
is the one component that cannot be run in a test.

The §18 exit criteria this covers:

  * a message round-trips to a completed task and a logged outbound send
  * a duplicate delivery produces one task and one outbound
  * rate limiting queues rather than drops
  * every §9 Channel event reaches the stream the UI subscribes to,
    carrying a correlation id that ties back to the originating task
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from tests.fixtures.cowork_harness import (
    CoworkStack,
    build_zone_config,
    inbound_payload,
    open_channels,
    open_stack,
)

from backend.core.interfaces import ChannelName, SendRequest, TaskStatus
from backend.core.result import ErrorResult, Ok
from backend.events.types import ChannelEvent, CoworkEvent
from backend.managers.channels.rate_limit import TokenBucket
from backend.managers.cowork.worker import ObserverAgent, ZoneWorker

pytestmark = pytest.mark.integration


async def _wait_for_completion(stack: CoworkStack, expected: int, timeout: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        snapshot = await stack.board.snapshot(stack.manager.zone_id)
        if snapshot.depth(TaskStatus.COMPLETED) >= expected:
            return True
        await asyncio.sleep(0.05)
    return False


class TestTheFullInboundToOutboundPath:
    async def test_a_message_becomes_a_completed_task_and_a_sent_reply(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(
            tmp_path, config=build_zone_config(members=("ObserverAgent",))
        )
        channel = open_channels(stack)
        worker = ZoneWorker(stack.manager, ObserverAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            await worker.start()

            ingested = await channel.service.ingest(
                ChannelName.TELEGRAM, inbound_payload(text="are you there?")
            )
            assert isinstance(ingested, Ok)
            assert ingested.value is not None
            task_id = ingested.value.id

            assert await _wait_for_completion(stack, 1)
            task = await stack.board.get(task_id)
            assert task is not None
            assert task.status is TaskStatus.COMPLETED
            # The agent observed ids, and never the body — the body stays
            # in channel_messages (§9, §14).
            assert task.result is not None
            assert task.result["observed"] is True
            assert "are you there?" not in str(task.payload)

            sent = await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="yes, I am here",
                    idempotency_key=f"reply:{task_id}",
                    correlation_id=task.correlation_id,
                )
            )
            assert isinstance(sent, Ok)
            assert len(channel.adapter.sent) == 1

            history = await channel.channels.fetch_thread(ChannelName.TELEGRAM, "chat-1")
            assert isinstance(history, Ok)
            # Both halves of the exchange are stored, oldest first.
            assert [message.text for message in history.value] == [
                "are you there?",
                "yes, I am here",
            ]
        finally:
            await worker.stop()
            await stack.close()

    async def test_a_duplicate_delivery_produces_one_task_and_one_send(
        self, tmp_path: Path
    ) -> None:
        """At-least-once delivery, exactly-once effect. Both dedupe gates
        are load-bearing: the message gate stops a second row, the board
        gate stops a second task."""
        stack = await open_stack(
            tmp_path, config=build_zone_config(members=("ObserverAgent",))
        )
        channel = open_channels(stack)
        worker = ZoneWorker(stack.manager, ObserverAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            await worker.start()

            first = await channel.service.ingest(ChannelName.TELEGRAM, inbound_payload())
            second = await channel.service.ingest(ChannelName.TELEGRAM, inbound_payload())

            assert isinstance(first, Ok) and first.value is not None
            # A redelivery reports success with nothing new, so the
            # caller stops retrying instead of treating it as a failure.
            assert isinstance(second, Ok) and second.value is None

            assert await _wait_for_completion(stack, 1)
            snapshot = await stack.board.snapshot(stack.manager.zone_id)
            assert snapshot.total == 1
            assert len(stack.recorder.of_type(ChannelEvent.MESSAGE_RECEIVED)) == 1

            request = SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id="chat-1",
                text="one reply only",
                idempotency_key="reply-key",
            )
            await channel.channels.send_message(request)
            await channel.channels.send_message(request)
            assert len(channel.adapter.sent) == 1
        finally:
            await worker.stop()
            await stack.close()


class TestEveryChannelEventReachesTheStream:
    async def test_all_four_appear_with_a_correlation_id_tying_back_to_the_task(
        self, tmp_path: Path
    ) -> None:
        """§9's Channel category in full, on ZONE_STREAM_PATTERNS — the
        same subscription the UI WebSocket uses."""
        stack = await open_stack(
            tmp_path, config=build_zone_config(members=("ObserverAgent",))
        )
        clock_time = {"t": 0.0}

        def now() -> float:
            return clock_time["t"]

        async def sleep(seconds: float) -> None:
            clock_time["t"] += seconds

        limiter = TokenBucket(capacity=1, refill_per_second=1.0, clock=now, sleep=sleep)
        channel = open_channels(stack, limiter=limiter)
        worker = ZoneWorker(stack.manager, ObserverAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            await worker.start()

            ingested = await channel.service.ingest(ChannelName.TELEGRAM, inbound_payload())
            assert isinstance(ingested, Ok) and ingested.value is not None
            task = ingested.value
            assert await _wait_for_completion(stack, 1)

            # One good send, one that the vendor rejects, one that has to
            # wait on the limiter — which produces the remaining three
            # events between them.
            await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="first",
                    idempotency_key="k1",
                    correlation_id=task.correlation_id,
                )
            )
            channel.adapter.fail_next_send = None
            await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="second",
                    idempotency_key="k2",
                    correlation_id=task.correlation_id,
                )
            )
            from backend.core.interfaces import ChannelErrorCode

            channel.adapter.fail_next_send = ChannelErrorCode.TRANSPORT_FAILURE
            failed = await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="third",
                    idempotency_key="k3",
                    correlation_id=task.correlation_id,
                )
            )
            assert isinstance(failed, ErrorResult)

            published = set(stack.recorder.types())
            for event in (
                ChannelEvent.MESSAGE_RECEIVED,
                ChannelEvent.MESSAGE_SENT,
                ChannelEvent.SEND_FAILED,
                ChannelEvent.RATE_LIMITED,
            ):
                assert str(event) in published, f"{event} never reached the stream"

            # Every channel event correlates to the task's own chain, and
            # so does the task itself — one id reconstructs the whole
            # exchange (§13).
            channel_events = [
                recorded
                for recorded in stack.recorder.events
                if recorded.event_type.startswith("channel.")
            ]
            assert {recorded.correlation_id for recorded in channel_events} == {
                task.correlation_id
            }
            board_events = stack.recorder.of_type(CoworkEvent.TASK_CREATED)
            assert board_events[0].correlation_id == task.correlation_id
        finally:
            await worker.stop()
            await stack.close()


class TestTelegramPollingLoop:
    """The real adapter and the real loop, against a mocked Telegram.

    Everything between ``getUpdates`` and a completed task is production
    code; only the vendor's HTTP responses are supplied by the test.
    """

    async def test_updates_are_ingested_and_the_offset_acknowledges_them(
        self, tmp_path: Path
    ) -> None:
        import httpx
        from tests.fixtures.telegram_fixtures import message_update

        from backend.managers.channels.adapters.telegram_bot_adapter import TelegramBotAdapter
        from backend.managers.channels.channel_manager import ChannelManager
        from backend.managers.channels.repositories import (
            MessageRepository,
            ThreadRepository,
        )
        from backend.security.credentials import StaticCredentialResolver
        from backend.services.channel_inbound import (
            ChannelInboundService,
            TelegramPollingLoop,
        )

        batches = [
            [message_update(update_id=1, message_id=10, text="first")],
            # Telegram redelivers until a higher offset is requested; the
            # second batch replays the first message alongside a new one,
            # which is the case the two dedupe gates exist for.
            [
                message_update(update_id=1, message_id=10, text="first"),
                message_update(update_id=2, message_id=11, text="second"),
            ],
        ]
        offsets: list[int | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            body = json.loads(request.content)
            offsets.append(body.get("offset"))
            batch = batches.pop(0) if batches else []
            return httpx.Response(200, json={"ok": True, "result": batch})

        stack = await open_stack(
            tmp_path, config=build_zone_config(members=("ObserverAgent",))
        )
        adapter = TelegramBotAdapter(
            StaticCredentialResolver({"telegram_bot": "1:test"}),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        channels = ChannelManager(
            adapters=[adapter],
            threads=ThreadRepository(stack.db),
            messages=MessageRepository(stack.db),
            events=stack.bus,
        )
        loop = TelegramPollingLoop(
            adapter=adapter,
            service=ChannelInboundService(channels=channels, zone=stack.manager),
            poll_timeout=0,
        )
        worker = ZoneWorker(stack.manager, ObserverAgent(), poll_interval=0.05)
        try:
            await stack.manager.start()
            await worker.start()

            assert await loop.poll_once() == 1
            # The replayed message is not ingested a second time; only the
            # genuinely new one is.
            assert await loop.poll_once() == 1

            assert await _wait_for_completion(stack, 2)
            snapshot = await stack.board.snapshot(stack.manager.zone_id)
            assert snapshot.total == 2
            # First poll asks for nothing in particular; each later poll
            # acknowledges everything seen so far.
            assert offsets == [None, 2]
        finally:
            await worker.stop()
            await stack.close()

    async def test_an_unhandleable_update_still_advances_the_offset(
        self, tmp_path: Path
    ) -> None:
        """Otherwise one sticker wedges the loop forever."""
        import httpx
        from tests.fixtures.telegram_fixtures import NON_TEXT_UPDATE

        from backend.managers.channels.adapters.telegram_bot_adapter import TelegramBotAdapter
        from backend.managers.channels.channel_manager import ChannelManager
        from backend.managers.channels.repositories import (
            MessageRepository,
            ThreadRepository,
        )
        from backend.security.credentials import StaticCredentialResolver
        from backend.services.channel_inbound import (
            ChannelInboundService,
            TelegramPollingLoop,
        )

        offsets: list[int | None] = []
        served = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            offsets.append(json.loads(request.content).get("offset"))
            served["count"] += 1
            batch = [NON_TEXT_UPDATE] if served["count"] == 1 else []
            return httpx.Response(200, json={"ok": True, "result": batch})

        stack = await open_stack(tmp_path)
        adapter = TelegramBotAdapter(
            StaticCredentialResolver({"telegram_bot": "1:test"}),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        channels = ChannelManager(
            adapters=[adapter],
            threads=ThreadRepository(stack.db),
            messages=MessageRepository(stack.db),
            events=stack.bus,
        )
        loop = TelegramPollingLoop(
            adapter=adapter,
            service=ChannelInboundService(channels=channels, zone=stack.manager),
            poll_timeout=0,
        )
        try:
            await stack.manager.start()
            assert await loop.poll_once() == 0
            await loop.poll_once()
            assert offsets == [None, NON_TEXT_UPDATE["update_id"] + 1]
        finally:
            await stack.close()
