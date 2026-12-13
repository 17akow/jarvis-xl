"""ChannelManager behaviour (COWORK_ZONE.md §3.2, §4.2).

A real database, real repositories, real event bus — only the *vendor* is
faked. Every property under test is a persistence or ordering property
(a unique key winning, a reservation being released, an event firing
once), and a fake repository would let all of them pass while the real
thing was broken.
"""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.cowork_harness import inbound_payload, open_channels, open_stack

from backend.core.interfaces import (
    ChannelCapability,
    ChannelErrorCode,
    ChannelName,
    SendRequest,
)
from backend.core.result import ErrorResult, Ok
from backend.events.types import ChannelEvent
from backend.managers.channels.adapters.fake_channel_adapter import FakeChannelAdapter
from backend.managers.channels.rate_limit import TokenBucket


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


class TestCapability:
    async def test_a_declared_capability_is_permitted(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            channels = open_channels(stack).channels
            assert isinstance(
                channels.require_capability(ChannelName.TELEGRAM, ChannelCapability.SEND_TEXT),
                Ok,
            )
        finally:
            await stack.close()

    async def test_an_undeclared_capability_is_a_typed_error_not_an_http_status(
        self, tmp_path: Path
    ) -> None:
        """§4.2: "Missing capability is a typed error at plan time, not a
        400 at runtime." The check is synchronous and callable before any
        I/O, which is what "at plan time" means."""
        stack = await open_stack(tmp_path)
        try:
            channels = open_channels(stack).channels
            refused = channels.require_capability(
                ChannelName.TELEGRAM, ChannelCapability.PUBLISH_REEL
            )
            assert isinstance(refused, ErrorResult)
            assert refused.code == ChannelErrorCode.CAPABILITY_UNSUPPORTED
        finally:
            await stack.close()

    async def test_an_unregistered_channel_is_distinguishable_from_a_missing_capability(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            channels = open_channels(stack).channels
            unknown = channels.require_capability(
                ChannelName.INSTAGRAM, ChannelCapability.SEND_TEXT
            )
            assert isinstance(unknown, ErrorResult)
            assert unknown.code == ChannelErrorCode.UNKNOWN_CHANNEL
        finally:
            await stack.close()

    async def test_a_send_without_the_capability_never_reaches_the_vendor(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            adapter = FakeChannelAdapter(capabilities=frozenset({ChannelCapability.READ_THREAD}))
            channels = open_channels(stack, adapter=adapter).channels
            refused = await channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="hi",
                    idempotency_key="k1",
                )
            )
            assert isinstance(refused, ErrorResult)
            assert refused.code == ChannelErrorCode.CAPABILITY_UNSUPPORTED
            assert adapter.sent == []
        finally:
            await stack.close()


class TestInboundIdempotency:
    async def test_one_message_is_recorded_once_and_announced_once(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            payload = inbound_payload()

            first = await channel.channels.receive(
                zone_id=stack.manager.zone_id, channel=ChannelName.TELEGRAM, raw_payload=payload
            )
            second = await channel.channels.receive(
                zone_id=stack.manager.zone_id, channel=ChannelName.TELEGRAM, raw_payload=payload
            )

            assert isinstance(first, Ok) and not first.value.is_duplicate
            # A redelivery is a success, not an error: the vendor did its
            # job. The caller learns not to act twice, which is the
            # difference between idempotent and inert.
            assert isinstance(second, Ok) and second.value.is_duplicate
            assert len(stack.recorder.of_type(ChannelEvent.MESSAGE_RECEIVED)) == 1
        finally:
            await stack.close()

    async def test_a_redelivery_reuses_the_same_thread(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            first = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(message_id="m1"),
            )
            second = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(message_id="m2"),
            )
            assert isinstance(first, Ok) and isinstance(second, Ok)
            assert first.value.thread.id == second.value.thread.id
        finally:
            await stack.close()

    async def test_a_malformed_payload_is_returned_not_raised(self, tmp_path: Path) -> None:
        """Inbound is attacker-controllable (§14). An unparseable payload
        is an expected event on a public surface, not a fault."""
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            rejected = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload={"nonsense": True},
            )
            assert isinstance(rejected, ErrorResult)
            assert rejected.code == ChannelErrorCode.MALFORMED_PAYLOAD
        finally:
            await stack.close()

    async def test_a_correlation_id_is_derived_and_stable_across_redelivery(
        self, tmp_path: Path
    ) -> None:
        """§13's chain must survive a redelivery rather than starting a
        second one."""
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            first = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(),
            )
            second = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(),
            )
            assert isinstance(first, Ok) and isinstance(second, Ok)
            assert first.value.correlation_id == second.value.correlation_id
            assert first.value.correlation_id == "telegram:msg-1"
        finally:
            await stack.close()


class TestOutboundIdempotency:
    async def _seed_thread(self, stack, channel) -> None:
        await channel.channels.receive(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            raw_payload=inbound_payload(),
        )

    async def test_the_same_key_sends_once(self, tmp_path: Path) -> None:
        """§3.2: "duplicates are dropped, not resent"."""
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            await self._seed_thread(stack, channel)
            request = SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id="chat-1",
                text="hello back",
                idempotency_key="reply-to-msg-1",
            )

            first = await channel.channels.send_message(request)
            second = await channel.channels.send_message(request)

            assert isinstance(first, Ok) and not first.value.deduplicated
            # The caller sees success either way — that is what makes a
            # retry safe — but the distinction stays observable.
            assert isinstance(second, Ok) and second.value.deduplicated
            assert second.value.external_message_id == first.value.external_message_id
            assert len(channel.adapter.sent) == 1
            assert len(stack.recorder.of_type(ChannelEvent.MESSAGE_SENT)) == 1
        finally:
            await stack.close()

    async def test_a_failed_send_frees_its_key_for_a_retry(self, tmp_path: Path) -> None:
        """Otherwise one transient network error makes a message
        permanently unsendable."""
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            await self._seed_thread(stack, channel)
            channel.adapter.fail_next_send = ChannelErrorCode.TRANSPORT_FAILURE
            request = SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id="chat-1",
                text="hello back",
                idempotency_key="reply-1",
            )

            failed = await channel.channels.send_message(request)
            assert isinstance(failed, ErrorResult)
            assert len(stack.recorder.of_type(ChannelEvent.SEND_FAILED)) == 1

            retried = await channel.channels.send_message(request)
            assert isinstance(retried, Ok)
            assert not retried.value.deduplicated
            assert len(channel.adapter.sent) == 1
        finally:
            await stack.close()

    async def test_a_send_into_an_unknown_thread_is_refused(self, tmp_path: Path) -> None:
        """This phase replies; it does not open conversations. Inventing
        the thread would hide a caller bug."""
        stack = await open_stack(tmp_path)
        try:
            channel = open_channels(stack)
            refused = await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="never-seen",
                    text="hi",
                    idempotency_key="k",
                )
            )
            assert isinstance(refused, ErrorResult)
            assert refused.code == ChannelErrorCode.THREAD_NOT_FOUND
            assert channel.adapter.sent == []
        finally:
            await stack.close()


class TestRateLimitingInTheSendPath:
    async def test_the_send_past_the_burst_queues_and_announces_itself(
        self, tmp_path: Path
    ) -> None:
        """Acceptance: N+1 sends within the window queue the (N+1)th
        rather than sending it immediately or dropping it."""
        stack = await open_stack(tmp_path)
        try:
            clock = FakeClock()
            limiter = TokenBucket(
                capacity=2, refill_per_second=1.0, clock=clock.now, sleep=clock.sleep
            )
            channel = open_channels(stack, limiter=limiter)
            await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(),
            )

            for index in range(3):
                sent = await channel.channels.send_message(
                    SendRequest(
                        channel=ChannelName.TELEGRAM,
                        external_thread_id="chat-1",
                        text=f"message {index}",
                        idempotency_key=f"key-{index}",
                    )
                )
                assert isinstance(sent, Ok)

            # Nothing dropped: all three reached the vendor.
            assert len(channel.adapter.sent) == 3
            # The third waited, and said so exactly once.
            assert clock.t == 1.0
            limited = stack.recorder.of_type(ChannelEvent.RATE_LIMITED)
            assert len(limited) == 1
            assert limited[0].payload["waited_seconds"] == 1.0
        finally:
            await stack.close()


class TestTheFakeBehavesLikeARealAdapterFromTheCallerSide:
    """Not "imitates Telegram" — an adapter exists so callers cannot tell
    vendors apart, so what must match is the contract, not the wire
    format."""

    async def test_it_returns_the_contract_types_and_error_codes(
        self, tmp_path: Path
    ) -> None:
        adapter = FakeChannelAdapter()
        assert adapter.channel is ChannelName.TELEGRAM
        assert ChannelCapability.SEND_TEXT in adapter.capabilities()

        malformed = adapter.normalize_inbound({"thread_id": "t"})
        assert isinstance(malformed, ErrorResult)
        assert malformed.code == ChannelErrorCode.MALFORMED_PAYLOAD

        normalized = adapter.normalize_inbound(inbound_payload())
        assert isinstance(normalized, Ok)
        assert normalized.value.channel is ChannelName.TELEGRAM

        healthy = await adapter.health_check()
        assert isinstance(healthy, Ok)

        unhealthy = await FakeChannelAdapter(healthy=False).health_check()
        assert isinstance(unhealthy, ErrorResult)
        assert unhealthy.code == ChannelErrorCode.TRANSPORT_FAILURE
