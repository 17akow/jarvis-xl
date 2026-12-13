"""Phase 2b exit criteria (COWORK_ZONE.md §7.3, §18), end to end.

Real policy, real guardrails, real repositories, real audit chain, real
worker loop. Two doubles: the vendor and the model.

Covered here:

  * an L2 draft sends only after /approve and never after /reject
  * an L3 verdict sends immediately, and the owner is told in time to
    undo it
  * recall inside the window withdraws; after the window it is refused
    server-side and the vendor is never called
  * a quota breach blocks the autonomous send and demotes to approval
  * every new path writes an audit row
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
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

from backend.core.interfaces import (
    AutonomyLevel,
    ChannelName,
    PeerTier,
    TaskPriority,
    TaskStatus,
    TaskSubmission,
    TaskType,
)
from backend.core.result import Ok
from backend.events.types import ChannelEvent
from backend.managers.cowork.repositories.approvals import ApprovalDecision
from backend.managers.cowork.repositories.audit import AuditAction
from backend.managers.cowork.worker import ZoneWorker

pytestmark = pytest.mark.integration

PEER = "peer-1"
LONG_AGO = datetime.now(UTC) - timedelta(days=30)
DEFAULT_DISCLOSURE = "— sent by J.A.R.V.I.S on Alex's behalf"


async def _open(tmp_path: Path, *, promoted: bool = False, **kwargs):
    stack = await open_stack(
        tmp_path, config=build_zone_config(members=("TelegramAgent",))
    )
    channel = open_channels(stack)
    autonomy = open_autonomy(stack, channel, **kwargs)
    await seed_owner_thread(stack, channel)
    await stack.manager.start()
    if promoted:
        record = await autonomy.peers.seed(
            zone_id=stack.manager.zone_id,
            channel=str(ChannelName.TELEGRAM),
            peer_id=PEER,
            tier=PeerTier.A,
        )
        await autonomy.peers.start_shadow(record.id, LONG_AGO)
        await autonomy.peers.record_measurement(
            record.id, agreement_rate=0.97, sample_size=30
        )
    return stack, channel, autonomy


async def _deliver(stack, channel, autonomy, *, text="are you free tomorrow?"):
    worker = ZoneWorker(stack.manager, autonomy.agent, poll_interval=0.02)
    await worker.start()
    try:
        received = await channel.channels.receive(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            raw_payload=inbound_payload(text=text, peer_id=PEER),
        )
        assert isinstance(received, Ok)
        inbound = received.value.inbound
        submitted = await stack.manager.submit_task(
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
        assert isinstance(submitted, Ok)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10.0
        while loop.time() < deadline:
            task = await stack.board.get(submitted.value.id)
            if task is not None and task.status.is_terminal:
                return task
            await asyncio.sleep(0.02)
        raise AssertionError("task never reached a terminal state")
    finally:
        await worker.stop()


def _to_peer(channel):
    return [r for r in channel.adapter.sent if r.external_thread_id == "chat-1"]


async def _prior_send(stack, channel) -> None:
    """One outbound already on the clock, against the quota.

    The inbound has to come first: Phase 1 refuses to send into a thread
    that has never received anything, which is the behaviour that makes
    "this phase replies, it does not open conversations" true.
    """
    from backend.core.interfaces import SendRequest

    await channel.channels.receive(
        zone_id=stack.manager.zone_id,
        channel=ChannelName.TELEGRAM,
        raw_payload=inbound_payload(message_id="seed", peer_id=PEER),
    )
    sent = await channel.channels.send_message(
        SendRequest(
            channel=ChannelName.TELEGRAM,
            external_thread_id="chat-1",
            text="earlier reply",
            idempotency_key="earlier",
        )
    )
    assert isinstance(sent, Ok), sent


class TestL2ApproveAndReject:
    async def test_approve_sends_and_reject_does_not(self, tmp_path: Path) -> None:
        """§6.5's names, bound to the mechanism 2a already built."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            await _deliver(stack, channel, autonomy)
            short_id = (await autonomy.approvals.list_pending(stack.manager.zone_id))[
                0
            ].short_id

            answer = await autonomy.commands.handle(
                f"/approve {short_id}", correlation_id="c"
            )
            assert "Sent" in answer
            assert len(_to_peer(channel)) == 1
        finally:
            await stack.close()

    async def test_reject_discards_and_records_the_outcome(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            await _deliver(stack, channel, autonomy)
            short_id = (await autonomy.approvals.list_pending(stack.manager.zone_id))[
                0
            ].short_id

            answer = await autonomy.commands.handle(
                f"/reject {short_id}", correlation_id="c"
            )
            assert "Dropped" in answer
            assert _to_peer(channel) == []
            decided = await autonomy.approvals.list_decided(stack.manager.zone_id)
            assert decided[0].decision == ApprovalDecision.DROPPED
        finally:
            await stack.close()


class TestL3Sends:
    async def test_a_promoted_peer_gets_an_immediate_reply(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await _open(tmp_path, promoted=True)
        try:
            task = await _deliver(stack, channel, autonomy)

            assert task.status is TaskStatus.COMPLETED
            assert task.result["sent"] is True
            assert task.result["level"] == str(AutonomyLevel.L3_AUTONOMOUS)
            assert [r.text for r in _to_peer(channel)] == ["Sure, that works for me."]
            # Nothing is waiting on the owner — that is what L3 means.
            assert await autonomy.approvals.list_pending(stack.manager.zone_id) == ()
        finally:
            await stack.close()

    async def test_the_owner_is_told_in_time_to_undo_it(self, tmp_path: Path) -> None:
        """§7.3 point 3 says the owner taps Undo "in the digest". A
        ninety-second window and a digest are incompatible: a recall you
        learn about after it expired is not a recall."""
        stack, channel, autonomy = await _open(tmp_path, promoted=True)
        try:
            await _deliver(stack, channel, autonomy)
            to_owner = [
                r for r in channel.adapter.sent if r.external_thread_id == OWNER_CHAT_ID
            ]
            assert len(to_owner) == 1
            assert "Sure, that works for me." in to_owner[0].text
            # A button, not an instruction to type. Ninety seconds is not
            # enough time to read a command off one message and type it.
            assert [b.label for b in to_owner[0].buttons] == ["↩️ Qaytarib olish"]
            assert "90s" in to_owner[0].text
        finally:
            await stack.close()

    async def test_the_kill_switch_stops_a_send_already_in_flight(
        self, tmp_path: Path
    ) -> None:
        """The layer Phase 2a documented and did not implement."""
        stack, channel, autonomy = await _open(tmp_path, promoted=True)
        try:
            await autonomy.commands.handle("/kill", correlation_id="c")
            # The zone refuses new work, so the agent is driven directly —
            # which is exactly the mid-flight case the check exists for.
            received = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(peer_id=PEER),
            )
            from backend.core.interfaces import CoworkTask

            task = CoworkTask(
                id="t1",
                zone_id=stack.manager.zone_id,
                task_type=TaskType.TG_REPLY,
                status=TaskStatus.RUNNING,
                priority=TaskPriority.HIGH,
                payload={
                    "channel": str(ChannelName.TELEGRAM),
                    "thread_id": received.value.thread.id,
                    "external_thread_id": "chat-1",
                    "external_message_id": received.value.inbound.external_message_id,
                    "peer_id": PEER,
                    "conversation_kind": "direct",
                },
                correlation_id="halt-test",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            result = await autonomy.agent.execute(task)

            assert result.output["halted"] is True
            assert _to_peer(channel) == []
        finally:
            await stack.close()


class TestRecall:
    async def test_undo_inside_the_window_withdraws_the_message(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path, promoted=True)
        try:
            await _deliver(stack, channel, autonomy)
            sent_id = _to_peer(channel)[0].idempotency_key

            answer = await autonomy.commands.handle("/undo", correlation_id="c")

            assert "Withdrawn" in answer
            assert len(channel.adapter.deleted) == 1
            assert sent_id  # the send happened at all
            assert stack.recorder.of_type(ChannelEvent.MESSAGE_RECALLED)
        finally:
            await stack.close()

    async def test_undo_after_the_window_is_refused_and_calls_nothing(
        self, tmp_path: Path
    ) -> None:
        """Acceptance criterion 4's second half. Telegram would happily
        delete it for another 48 hours; the window is ours, not theirs."""
        stack, channel, autonomy = await _open(
            tmp_path, promoted=True, autonomy_recall_seconds=1
        )
        try:
            await _deliver(stack, channel, autonomy)
            await asyncio.sleep(1.05)

            answer = await autonomy.commands.handle("/undo", correlation_id="c")

            assert "Nothing is still recallable" in answer
            assert channel.adapter.deleted == []
            assert channel.adapter.edited == []
        finally:
            await stack.close()

    async def test_an_approved_draft_is_not_recallable(self, tmp_path: Path) -> None:
        """The owner read it. There is nothing to undo, and the answer
        says so rather than claiming a window closed."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            await _deliver(stack, channel, autonomy)
            short_id = (await autonomy.approvals.list_pending(stack.manager.zone_id))[
                0
            ].short_id
            await autonomy.commands.handle(f"/send {short_id}", correlation_id="c")

            answer = await autonomy.commands.handle("/undo", correlation_id="c")
            assert "Nothing is still recallable" in answer
        finally:
            await stack.close()

    async def test_a_withdrawal_writes_an_audit_row(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await _open(tmp_path, promoted=True)
        try:
            await _deliver(stack, channel, autonomy)
            await autonomy.commands.handle("/undo", correlation_id="c")

            rows = await autonomy.audit.list_for_zone(stack.manager.zone_id)
            assert AuditAction.RECALLED in {row.action for row in rows}
            assert (await autonomy.audit.verify_chain(stack.manager.zone_id)).intact
        finally:
            await stack.close()


class TestQuotaBreach:
    async def test_a_breach_blocks_the_autonomous_send_and_demotes(
        self, tmp_path: Path
    ) -> None:
        """§7.3 point 5. The demotion is transient by the spec's wording,
        so what is asserted is the effect: the message did not go out
        unattended, and it is waiting for the owner instead."""
        from dataclasses import replace

        from config.cowork import DEFAULT_CONFIG

        stack, channel, autonomy = await _open(
            tmp_path,
            promoted=True,
            guardrails_config=replace(
                DEFAULT_CONFIG.guardrails, max_outbound_per_peer_hour=1
            ),
        )
        try:
            # One send already made this hour. The inbound comes first
            # because Phase 1 refuses to send into a thread that has
            # never received anything.
            await _prior_send(stack, channel)

            task = await _deliver(stack, channel, autonomy)

            assert task.status is TaskStatus.ESCALATED
            assert len(_to_peer(channel)) == 1  # only the earlier one
            pending = await autonomy.approvals.list_pending(stack.manager.zone_id)
            assert len(pending) == 1
            assert pending[0].autonomy_level == str(AutonomyLevel.L2_APPROVE)
        finally:
            await stack.close()

    async def test_the_demotion_lifts_itself_when_the_window_rolls(
        self, tmp_path: Path
    ) -> None:
        """No un-demotion step, because §7.3 provides none: the count
        falls and the peer is autonomous again."""
        from dataclasses import replace

        from config.cowork import DEFAULT_CONFIG

        stack, channel, autonomy = await _open(
            tmp_path,
            promoted=True,
            guardrails_config=replace(
                DEFAULT_CONFIG.guardrails, max_outbound_per_peer_hour=1
            ),
        )
        try:
            await _prior_send(stack, channel)
            # Age that send out of the counting window.
            await stack.db.execute(
                "UPDATE channel_messages SET created_at = ? WHERE idempotency_key = ?",
                ((datetime.now(UTC) - timedelta(hours=2)).isoformat(), "earlier"),
            )

            task = await _deliver(stack, channel, autonomy)
            assert task.result["sent"] is True
        finally:
            await stack.close()


class TestDigest:
    async def test_it_counts_what_actually_happened(self, tmp_path: Path) -> None:
        """Acceptance criterion 6, against a fixture set with known
        sends, approvals and blocks."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            await _deliver(stack, channel, autonomy, text="first question")
            short_id = (await autonomy.approvals.list_pending(stack.manager.zone_id))[
                0
            ].short_id
            await autonomy.commands.handle(f"/send {short_id}", correlation_id="c")

            digest = await autonomy.commands.handle("/digest", correlation_id="c")

            assert "digest — last 24h" in digest
            assert "you approved: 1 (0 edited)" in digest
            assert "awaiting you: 0" in digest
            assert "drafted: 1" in digest
        finally:
            await stack.close()

    async def test_it_reports_an_edit_as_an_edit(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            await _deliver(stack, channel, autonomy)
            short_id = (await autonomy.approvals.list_pending(stack.manager.zone_id))[
                0
            ].short_id
            await autonomy.commands.handle(
                f"/send {short_id} my own words", correlation_id="c"
            )

            digest = await autonomy.commands.handle("/digest", correlation_id="c")
            assert "you approved: 1 (1 edited)" in digest
        finally:
            await stack.close()

    async def test_it_names_the_guardrails_that_fired(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await _open(
            tmp_path, draft_text="the key is sk-abcdefghijklmnop1234567890"
        )
        try:
            await _deliver(stack, channel, autonomy)
            digest = await autonomy.commands.handle("/digest", correlation_id="c")
            assert "SecretLeakGuard" in digest
            assert "blocked: 1" in digest
        finally:
            await stack.close()

    async def test_a_mistyped_window_falls_back_rather_than_erroring(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path)
        try:
            answer = await autonomy.commands.handle("/digest soon", correlation_id="c")
            assert "digest — last 24h" in answer
        finally:
            await stack.close()


class TestTheDemotionIsVisible:
    """Acceptance criteria 5 and 8. The demotion is transient (§26.3), so
    what has to be observable is the decision that applied it — not a
    tier row, which deliberately does not change."""

    async def test_a_quota_breach_publishes_the_lowered_decision(
        self, tmp_path: Path
    ) -> None:
        from dataclasses import replace

        from config.cowork import DEFAULT_CONFIG

        from backend.events.types import GovernanceEvent

        stack, channel, autonomy = await _open(
            tmp_path,
            promoted=True,
            guardrails_config=replace(
                DEFAULT_CONFIG.guardrails, max_outbound_per_peer_hour=1
            ),
        )
        try:
            await _prior_send(stack, channel)
            await _deliver(stack, channel, autonomy)

            decisions = stack.recorder.of_type(GovernanceEvent.DECISION_MADE)
            final = decisions[-1].payload
            assert final["level"] == str(AutonomyLevel.L2_APPROVE)
            assert "quota_exceeded" in final["reason"]

            # And the tier row is untouched — that is what "until reset"
            # means, and a persisted demotion would need an un-demotion
            # step §7.3 never provides.
            record = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert record is not None and record.tier is PeerTier.A
        finally:
            await stack.close()

    async def test_the_breach_is_in_the_audit_trail(self, tmp_path: Path) -> None:
        from dataclasses import replace

        from config.cowork import DEFAULT_CONFIG

        stack, channel, autonomy = await _open(
            tmp_path,
            promoted=True,
            guardrails_config=replace(
                DEFAULT_CONFIG.guardrails, max_outbound_per_peer_hour=1
            ),
        )
        try:
            await _prior_send(stack, channel)
            task = await _deliver(stack, channel, autonomy)

            rows = await autonomy.audit.list_for_correlation(task.correlation_id)
            drafted = next(row for row in rows if row.action == AuditAction.DRAFTED)
            assert drafted.autonomy_level == str(AutonomyLevel.L2_APPROVE)
            assert "quota" in str(drafted.policy)
            assert any(
                check["guardrail"] == "QuotaGuard" and not check["passed"]
                for check in drafted.guardrails
            )
            assert (await autonomy.audit.verify_chain(stack.manager.zone_id)).intact
        finally:
            await stack.close()


class TestDisclosureReachesThePeer:
    """§7.3 point 8 end to end. The agent asks the model for the footer;
    this proves what happens when the model does not oblige — which
    §27.7 recorded as unchecked until now."""

    async def _with_disclosure(self, tmp_path: Path, draft: str, **kwargs):
        from dataclasses import replace

        from config.cowork import DEFAULT_CONFIG

        return await _open(
            tmp_path,
            draft_text=draft,
            autonomy=replace(DEFAULT_CONFIG.autonomy, disclosure_enabled=True),
            **kwargs,
        )

    async def test_an_l3_send_carries_the_footer_the_model_forgot(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await self._with_disclosure(
            tmp_path, "sure, tomorrow works", promoted=True
        )
        try:
            await _deliver(stack, channel, autonomy)

            delivered = _to_peer(channel)[0].text
            assert delivered.startswith("sure, tomorrow works")
            assert delivered.rstrip().endswith(
                DEFAULT_DISCLOSURE
            ), delivered
        finally:
            await stack.close()

    async def test_a_compliant_draft_is_not_stamped_twice(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await self._with_disclosure(
            tmp_path, f"sure, tomorrow works\n\n{DEFAULT_DISCLOSURE}", promoted=True
        )
        try:
            await _deliver(stack, channel, autonomy)
            assert _to_peer(channel)[0].text.count(DEFAULT_DISCLOSURE) == 1
        finally:
            await stack.close()

    async def test_a_draft_the_owner_approves_also_carries_it(
        self, tmp_path: Path
    ) -> None:
        """The guard runs on the candidate, so the footer is present in
        the stored draft — not bolted on at send time, where a /send with
        the owner's own text would bypass it."""
        stack, channel, autonomy = await self._with_disclosure(
            tmp_path, "happy to help"
        )
        try:
            await _deliver(stack, channel, autonomy)
            pending = await autonomy.approvals.list_pending(stack.manager.zone_id)
            assert DEFAULT_DISCLOSURE in pending[0].draft_text
        finally:
            await stack.close()


class TestShadowStandingIsLiveAndReadable:
    """Stage 3's monitoring surface, and the gap it closes.

    ShadowEvaluator existed from Phase 2b and nothing called it, so
    agreement_rate and sample_size would have stayed NULL and zero
    forever — a peer granted Tier A could never have been promoted. It
    now runs after every decision, which is the only moment the number
    can change.
    """

    async def _granted(self, tmp_path: Path):
        stack, channel, autonomy = await _open(tmp_path)
        record = await autonomy.peers.seed(
            zone_id=stack.manager.zone_id,
            channel=str(ChannelName.TELEGRAM),
            peer_id=PEER,
            tier=PeerTier.A,
        )
        await autonomy.shadow.start_shadow(record)
        return stack, channel, autonomy

    async def test_a_decision_updates_the_measurement(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await self._granted(tmp_path)
        try:
            before = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert before is not None
            assert before.sample_size == 0
            assert before.agreement_rate is None

            await _deliver(stack, channel, autonomy)
            short_id = (await autonomy.approvals.list_pending(stack.manager.zone_id))[
                0
            ].short_id
            await autonomy.commands.handle(f"/send {short_id}", correlation_id="c")

            after = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert after is not None
            assert after.sample_size == 1
            assert after.agreement_rate == 1.0
        finally:
            await stack.close()

    async def test_an_edit_lowers_the_rate(self, tmp_path: Path) -> None:
        """Verbatim-only agreement, visible in the number the owner reads."""
        stack, channel, autonomy = await self._granted(tmp_path)
        try:
            await _deliver(stack, channel, autonomy, text="first")
            first = (await autonomy.approvals.list_pending(stack.manager.zone_id))[0]
            await autonomy.commands.handle(
                f"/send {first.short_id} my own wording", correlation_id="c"
            )

            record = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert record is not None
            assert record.sample_size == 1
            assert record.agreement_rate == 0.0
        finally:
            await stack.close()

    async def test_peers_reports_what_is_still_missing(self, tmp_path: Path) -> None:
        stack, channel, autonomy = await self._granted(tmp_path)
        try:
            answer = await autonomy.commands.handle("/peers", correlation_id="c")
            assert PEER in answer
            assert "shadow" in answer
            # Both thresholds reported separately: a low rate and a small
            # sample call for different actions from the owner.
            assert "more exchanges" in answer
        finally:
            await stack.close()

    async def test_peers_says_so_when_the_whitelist_is_empty(
        self, tmp_path: Path
    ) -> None:
        """§7.3 point 1's empty whitelist is a real state, and the one in
        which nothing can exceed L1."""
        stack, channel, autonomy = await _open(tmp_path)
        try:
            answer = await autonomy.commands.handle("/peers", correlation_id="c")
            assert "No peer tiers granted" in answer
            assert "L1" in answer
        finally:
            await stack.close()

    async def test_a_promoted_peer_is_reported_as_promoted(
        self, tmp_path: Path
    ) -> None:
        stack, channel, autonomy = await _open(tmp_path, promoted=True)
        try:
            answer = await autonomy.commands.handle("/peers", correlation_id="c")
            assert "PROMOTED" in answer
        finally:
            await stack.close()
