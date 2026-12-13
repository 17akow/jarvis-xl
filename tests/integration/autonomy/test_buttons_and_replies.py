"""The two Telegram-native front doors (COWORK_ZONE.md §6.5, §15).

Both terminate in the same ``approve``/``reject`` the typed commands
call, which is what these tests are mostly here to hold: a second front
door must not become a second implementation, because two places to
settle an approval are two places for the audit row, the shadow
accounting and the idempotency to drift apart.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from tests.fixtures.cowork_harness import (
    OWNER_CHAT_ID,
    build_zone_config,
    inbound_payload,
    open_autonomy,
    open_channels,
    open_stack,
    seed_owner_thread,
)

from backend.core.interfaces import ChannelName, TaskPriority, TaskSubmission, TaskType
from backend.core.result import Ok
from backend.managers.cowork.repositories.approvals import ApprovalDecision
from backend.managers.cowork.repositories.audit import AuditAction
from backend.managers.cowork.worker import ZoneWorker

pytestmark = pytest.mark.integration

PEER = "peer-1"


async def _open(tmp_path: Path, **kwargs):
    stack = await open_stack(
        tmp_path, config=build_zone_config(members=("TelegramAgent",))
    )
    channel = open_channels(stack)
    autonomy = open_autonomy(stack, channel, **kwargs)
    await seed_owner_thread(stack, channel)
    await stack.manager.start()
    return stack, channel, autonomy


_MESSAGE_SEQ = itertools.count(1)


async def _draft(stack, channel, autonomy, *, text="are you free tomorrow?"):
    """Push one peer message through until a card is waiting.

    Each call uses a fresh vendor message id: the board collapses on it
    (§5.2), so a second call reusing one would silently produce no task
    and no draft — the dedupe working, and a confusing test failure.
    """
    import asyncio

    worker = ZoneWorker(stack.manager, autonomy.agent, poll_interval=0.02)
    await worker.start()
    try:
        received = await channel.channels.receive(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            raw_payload=inbound_payload(
                message_id=f"m{next(_MESSAGE_SEQ)}", text=text, peer_id=PEER
            ),
        )
        inbound = received.value.inbound
        await stack.manager.submit_task(
            TaskSubmission(
                task_type=TaskType.TG_REPLY,
                payload={
                    "channel": str(ChannelName.TELEGRAM),
                    "thread_id": received.value.thread.id,
                    "external_thread_id": inbound.external_thread_id,
                    "external_message_id": inbound.external_message_id,
                    "peer_id": inbound.peer_id,
                    "conversation_kind": str(inbound.conversation_kind),
                },
                priority=TaskPriority.HIGH,
                dedupe_key=inbound.external_message_id,
                correlation_id=received.value.correlation_id,
            )
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10.0
        while loop.time() < deadline:
            pending = await autonomy.approvals.list_pending(stack.manager.zone_id)
            if pending:
                return pending[-1]
            await asyncio.sleep(0.02)
        raise AssertionError("no draft appeared")
    finally:
        await worker.stop()


def _tap(action: str, *, chat: str = OWNER_CHAT_ID, callback_id: str = "cb-1"):
    return {"callback_id": callback_id, "thread_id": chat, "action": action}


def _to_peer(channel):
    return [r for r in channel.adapter.sent if r.external_thread_id == "chat-1"]


class TestTappingSend:
    async def test_it_sends_exactly_as_the_typed_command_does(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            normalized = channel.adapter.normalize_callback(_tap(f"ok:{draft.short_id}"))
            assert isinstance(normalized, Ok)

            answer = await autonomy.commands.handle_callback(normalized.value)

            assert "Sent" in answer
            assert [r.text for r in _to_peer(channel)] == [draft.draft_text]
            decided = await autonomy.approvals.list_decided(stack.manager.zone_id)
            assert decided[0].decision == ApprovalDecision.SENT
            # Verbatim, which is what §7.3 point 7 counts.
            assert not decided[0].was_edited
            rows = await autonomy.audit.list_for_zone(stack.manager.zone_id)
            assert AuditAction.SENT in {row.action for row in rows}
        finally:
            await stack.close()

    async def test_a_second_tap_is_a_no_op(self, tmp_path: Path) -> None:
        """The card stays on screen after a decision, so it stays
        tappable. A decision is terminal (§7.3), and the second tap must
        report that rather than send again."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            first = channel.adapter.normalize_callback(_tap(f"ok:{draft.short_id}"))
            await autonomy.commands.handle_callback(first.value)

            second = channel.adapter.normalize_callback(
                _tap(f"ok:{draft.short_id}", callback_id="cb-2")
            )
            answer = await autonomy.commands.handle_callback(second.value)

            assert "already" in answer.lower()
            assert len(_to_peer(channel)) == 1
        finally:
            await stack.close()

    async def test_a_tap_after_the_typed_path_decided_it_is_a_no_op(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            await autonomy.commands.handle(f"/send {draft.short_id}", correlation_id="c")

            tapped = channel.adapter.normalize_callback(_tap(f"ok:{draft.short_id}"))
            answer = await autonomy.commands.handle_callback(tapped.value)

            assert "already" in answer.lower()
            assert len(_to_peer(channel)) == 1
        finally:
            await stack.close()


class TestTappingDrop:
    async def test_it_discards_exactly_as_the_typed_command_does(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            tapped = channel.adapter.normalize_callback(_tap(f"no:{draft.short_id}"))

            answer = await autonomy.commands.handle_callback(tapped.value)

            assert "Dropped" in answer
            assert _to_peer(channel) == []
            decided = await autonomy.approvals.list_decided(stack.manager.zone_id)
            assert decided[0].decision == ApprovalDecision.DROPPED
        finally:
            await stack.close()


class TestTappingEdit:
    async def test_it_decides_nothing_and_asks_for_a_reply(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            tapped = channel.adapter.normalize_callback(_tap(f"ed:{draft.short_id}"))

            answer = await autonomy.commands.handle_callback(tapped.value)

            assert "reply" in answer.lower()
            assert _to_peer(channel) == []
            assert await autonomy.approvals.list_pending(stack.manager.zone_id)
        finally:
            await stack.close()


class TestAuthorization:
    async def test_a_tap_from_another_chat_is_refused(self, tmp_path: Path) -> None:
        """§14 does not bend because the input arrived as a tap."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            tapped = channel.adapter.normalize_callback(
                _tap(f"ok:{draft.short_id}", chat="chat-999")
            )

            answer = await autonomy.commands.handle_callback(tapped.value)

            assert "Not authorized" in answer
            assert _to_peer(channel) == []
            assert await autonomy.approvals.list_pending(stack.manager.zone_id)
        finally:
            await stack.close()


class TestReplyToEdit:
    async def test_replying_to_a_card_sends_the_owners_words(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            # The card's own message id is on the row by the time it is
            # pending, which is what makes a reply able to name it.
            assert draft.card_message_id is not None

            target = await autonomy.commands.pending_for_card(draft.card_message_id)
            assert target is not None
            answer = await autonomy.commands.handle_reply(target, "ertaga ish bor, juma?")

            assert "Sent" in answer
            assert [r.text for r in _to_peer(channel)] == ["ertaga ish bor, juma?"]
        finally:
            await stack.close()

    async def test_an_edited_send_counts_as_edited_not_verbatim(
        self, tmp_path: Path
    ) -> None:
        """The distinction §7.3 point 7's agreement rate is built on. It
        is computed from what was sent against what was drafted — this
        path has no way to assert otherwise."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            target = await autonomy.commands.pending_for_card(draft.card_message_id)
            assert target is not None
            await autonomy.commands.handle_reply(target, "my own wording entirely")

            decided = await autonomy.approvals.list_decided(stack.manager.zone_id)
            assert decided[0].was_edited
        finally:
            await stack.close()

    async def test_a_reply_to_a_decided_card_finds_nothing(
        self, tmp_path: Path
    ) -> None:
        """A settled draft's card is still on screen. Matching it would
        resurrect a closed decision."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            await autonomy.commands.handle(f"/send {draft.short_id}", correlation_id="c")

            assert await autonomy.commands.pending_for_card(draft.card_message_id) is None
        finally:
            await stack.close()


class TestTheTypedPathIsUntouched:
    """The regression requirement: this phase adds a front door, it does
    not alter the one that was there."""

    async def test_send_drop_approve_reject_all_still_work(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            for command, expected in (
                ("/send", "Sent"),
                ("/approve", "Sent"),
                ("/drop", "Dropped"),
                ("/reject", "Dropped"),
            ):
                # A distinct draft each time. Four identical replies in
                # one thread is what DuplicateGuard exists to stop, and
                # tripping it here would fail the test for a reason that
                # has nothing to do with the command under test.
                autonomy.provider.response_text = f"reply for {command}"
                draft = await _draft(stack, channel, autonomy, text=f"ping {command}")
                answer = await autonomy.commands.handle(
                    f"{command} {draft.short_id}", correlation_id="c"
                )
                assert expected in answer, command
        finally:
            await stack.close()

    async def test_send_with_text_still_edits(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            await autonomy.commands.handle(
                f"/send {draft.short_id} typed replacement", correlation_id="c"
            )
            assert [r.text for r in _to_peer(channel)] == ["typed replacement"]
            decided = await autonomy.approvals.list_decided(stack.manager.zone_id)
            assert decided[0].was_edited
        finally:
            await stack.close()


class TestStatusNamesThePeer:
    async def test_the_pending_listing_says_who_each_draft_is_for(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            draft = await _draft(stack, channel, autonomy)
            answer = await autonomy.commands.handle("/status", correlation_id="c")
            assert "Test Peer" in answer
            assert draft.short_id in answer
        finally:
            await stack.close()
