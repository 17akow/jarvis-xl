"""The recall window (COWORK_ZONE.md §7.3 point 3).

The rule this file exists to hold: **the deadline is enforced
server-side, before the vendor is called.** Leaving it to Telegram would
make the real window whatever Telegram allows for a bot's own message —
48 hours — rather than the 90 seconds §7.3 configured. A safety envelope
that is two days long is not the envelope anyone chose.

The states are also kept distinguishable on purpose. "That was not sent
autonomously", "you are too late" and "you already undid it" are three
different answers to the owner, and collapsing them into one failure
would make the second indistinguishable from the first at exactly the
moment the owner is anxious.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests.fixtures.cowork_harness import inbound_payload, open_channels, open_stack

from backend.core.interfaces import ChannelErrorCode, ChannelName, SendRequest
from backend.core.result import ErrorResult, Ok
from backend.events.types import ChannelEvent

NOTICE = "(message withdrawn)"


async def _sent(tmp_path: Path, *, recall_seconds: int = 90):
    stack = await open_stack(tmp_path)
    channel = open_channels(stack)
    await channel.channels.receive(
        zone_id=stack.manager.zone_id,
        channel=ChannelName.TELEGRAM,
        raw_payload=inbound_payload(),
    )
    receipt = await channel.channels.send_message(
        SendRequest(
            channel=ChannelName.TELEGRAM,
            external_thread_id="chat-1",
            text="on my way",
            idempotency_key="k1",
        ),
        recall_seconds=recall_seconds,
    )
    assert isinstance(receipt, Ok)
    return stack, channel, receipt.value


class TestInsideTheWindow:
    async def test_recall_deletes_the_message(self, tmp_path: Path) -> None:
        stack, channel, receipt = await _sent(tmp_path)
        try:
            result = await channel.channels.recall(
                ChannelName.TELEGRAM,
                receipt.external_message_id,
                withdrawal_notice=NOTICE,
            )
            assert isinstance(result, Ok)
            assert channel.adapter.deleted == [("chat-1", receipt.external_message_id)]
            assert channel.adapter.edited == []
        finally:
            await stack.close()

    async def test_a_refused_delete_falls_back_to_an_edit(self, tmp_path: Path) -> None:
        """An annotated message is worse than a vanished one and better
        than one that stays as written."""
        stack, channel, receipt = await _sent(tmp_path)
        try:
            channel.adapter.fail_next_delete = ChannelErrorCode.TRANSPORT_FAILURE
            result = await channel.channels.recall(
                ChannelName.TELEGRAM,
                receipt.external_message_id,
                withdrawal_notice=NOTICE,
            )
            assert isinstance(result, Ok)
            assert channel.adapter.deleted == []
            assert channel.adapter.edited == [
                ("chat-1", receipt.external_message_id, NOTICE)
            ]
        finally:
            await stack.close()

    async def test_it_publishes_message_recalled(self, tmp_path: Path) -> None:
        stack, channel, receipt = await _sent(tmp_path)
        try:
            await channel.channels.recall(
                ChannelName.TELEGRAM,
                receipt.external_message_id,
                withdrawal_notice=NOTICE,
            )
            recalled = stack.recorder.of_type(ChannelEvent.MESSAGE_RECALLED)
            assert len(recalled) == 1
            assert recalled[0].payload["method"] == "deleted"
        finally:
            await stack.close()

    async def test_a_second_recall_does_not_call_the_vendor_again(
        self, tmp_path: Path
    ) -> None:
        stack, channel, receipt = await _sent(tmp_path)
        try:
            await channel.channels.recall(
                ChannelName.TELEGRAM, receipt.external_message_id, withdrawal_notice=NOTICE
            )
            second = await channel.channels.recall(
                ChannelName.TELEGRAM, receipt.external_message_id, withdrawal_notice=NOTICE
            )
            assert isinstance(second, ErrorResult)
            assert second.code == ChannelErrorCode.RECALL_ALREADY_DONE
            assert len(channel.adapter.deleted) == 1
        finally:
            await stack.close()


class TestTheBoundary:
    async def test_one_second_before_the_deadline_still_works(
        self, tmp_path: Path
    ) -> None:
        stack, channel, receipt = await _sent(tmp_path, recall_seconds=90)
        try:
            just_inside = receipt.sent_at + timedelta(seconds=89)
            result = await channel.channels.recall(
                ChannelName.TELEGRAM,
                receipt.external_message_id,
                withdrawal_notice=NOTICE,
                at=just_inside,
            )
            assert isinstance(result, Ok)
        finally:
            await stack.close()

    async def test_at_the_deadline_it_is_refused(self, tmp_path: Path) -> None:
        """Exactly at, not just after: a window that includes its own
        closing instant is a window one second longer than configured,
        and the boundary is where an off-by-one hides."""
        stack, channel, receipt = await _sent(tmp_path, recall_seconds=90)
        try:
            result = await channel.channels.recall(
                ChannelName.TELEGRAM,
                receipt.external_message_id,
                withdrawal_notice=NOTICE,
                at=receipt.sent_at + timedelta(seconds=90),
            )
            assert isinstance(result, ErrorResult)
            assert result.code == ChannelErrorCode.RECALL_WINDOW_CLOSED
        finally:
            await stack.close()

    async def test_after_the_window_the_vendor_is_never_called(
        self, tmp_path: Path
    ) -> None:
        """The whole point of enforcing this server-side. Telegram would
        happily delete it for another 48 hours."""
        stack, channel, receipt = await _sent(tmp_path, recall_seconds=90)
        try:
            await channel.channels.recall(
                ChannelName.TELEGRAM,
                receipt.external_message_id,
                withdrawal_notice=NOTICE,
                at=receipt.sent_at + timedelta(hours=2),
            )
            assert channel.adapter.deleted == []
            assert channel.adapter.edited == []
        finally:
            await stack.close()


class TestMessagesThatWereNeverRecallable:
    async def test_a_send_with_no_window_cannot_be_recalled(
        self, tmp_path: Path
    ) -> None:
        """A draft the owner approved does not need undoing — they read
        it. The answer says so rather than claiming the window closed."""
        stack, channel, receipt = await _sent(tmp_path, recall_seconds=0)
        try:
            result = await channel.channels.recall(
                ChannelName.TELEGRAM, receipt.external_message_id, withdrawal_notice=NOTICE
            )
            assert isinstance(result, ErrorResult)
            assert result.code == ChannelErrorCode.RECALL_NOT_AVAILABLE
        finally:
            await stack.close()

    async def test_an_unknown_message_is_not_found(self, tmp_path: Path) -> None:
        stack, channel, _ = await _sent(tmp_path)
        try:
            result = await channel.channels.recall(
                ChannelName.TELEGRAM, "telegram:never-sent", withdrawal_notice=NOTICE
            )
            assert isinstance(result, ErrorResult)
            assert result.code == ChannelErrorCode.THREAD_NOT_FOUND
        finally:
            await stack.close()


class TestListingWhatIsStillUndoable:
    async def test_only_open_windows_are_listed(self, tmp_path: Path) -> None:
        stack, channel, receipt = await _sent(tmp_path, recall_seconds=90)
        try:
            open_now = await channel.channels.recallable(
                ChannelName.TELEGRAM, at=receipt.sent_at + timedelta(seconds=10)
            )
            assert [row.external_message_id for row in open_now] == [
                receipt.external_message_id
            ]

            later = await channel.channels.recallable(
                ChannelName.TELEGRAM, at=receipt.sent_at + timedelta(seconds=120)
            )
            assert later == ()
        finally:
            await stack.close()

    async def test_a_withdrawn_message_drops_off_the_list(self, tmp_path: Path) -> None:
        stack, channel, receipt = await _sent(tmp_path)
        try:
            await channel.channels.recall(
                ChannelName.TELEGRAM, receipt.external_message_id, withdrawal_notice=NOTICE
            )
            assert await channel.channels.recallable(ChannelName.TELEGRAM) == ()
        finally:
            await stack.close()

    async def test_newest_first(self, tmp_path: Path) -> None:
        """`/undo` with no argument means "the thing I just watched go
        out"."""
        stack, channel, first = await _sent(tmp_path)
        try:
            second = await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="and one more",
                    idempotency_key="k2",
                ),
                recall_seconds=90,
            )
            assert isinstance(second, Ok)
            listed = await channel.channels.recallable(
                ChannelName.TELEGRAM, at=datetime.now(UTC)
            )
            assert listed[0].external_message_id == second.value.external_message_id
        finally:
            await stack.close()
