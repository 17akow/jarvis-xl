"""Shadow-mode agreement and the promotion gate (§7.3 point 7).

Two fixture sets carry the acceptance criterion: one that should promote
and one that should not. Everything else here defends the definition of
agreement, because that definition is what a promotion decision rests on.

Nothing in this file measures calendar time. §18's exit criterion is a
production condition; what is proven here is the mechanism.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config.cowork import DEFAULT_CONFIG
from tests.fixtures.cowork_harness import (
    inbound_payload,
    open_autonomy,
    open_channels,
    open_stack,
)

from backend.core.interfaces import ChannelName, PeerTier
from backend.events.types import GovernanceEvent
from backend.managers.cowork.repositories.approvals import ApprovalDecision
from backend.services.autonomy import score

NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)
LONG_AGO = NOW - timedelta(days=30)
PEER = "peer-1"


class _Request:
    """The two fields scoring reads, without a database."""

    def __init__(self, decision: str | None, draft: str, sent: str | None) -> None:
        self.id = "a1"
        self.decision = decision
        self.draft_text = draft
        self.sent_text = sent

    @property
    def was_edited(self) -> bool:
        return (
            self.decision == ApprovalDecision.SENT
            and self.sent_text is not None
            and self.sent_text.strip() != self.draft_text.strip()
        )


class TestWhatCountsAsAgreement:
    def test_sent_unchanged_agrees(self) -> None:
        exchange = score(_Request(ApprovalDecision.SENT, "on my way", "on my way"))
        assert exchange is not None
        assert exchange.agreed
        assert exchange.similarity == 1.0

    def test_whitespace_alone_is_not_an_edit(self) -> None:
        exchange = score(_Request(ApprovalDecision.SENT, "on my way", " on my way\n"))
        assert exchange is not None and exchange.agreed

    def test_an_edited_send_disagrees(self) -> None:
        """Stricter than a similarity score, and the only measure that
        answers the question: at L3 this draft goes out verbatim, so a
        draft the owner had to fix would have gone out wrong."""
        exchange = score(
            _Request(ApprovalDecision.SENT, "I'll be there at six", "I'll be there at seven")
        )
        assert exchange is not None
        assert not exchange.agreed
        # The similarity is still recorded: "changed one word forty
        # times" and "rewrote it forty times" are different problems.
        assert 0.8 < exchange.similarity < 1.0

    def test_a_dropped_draft_disagrees(self) -> None:
        exchange = score(_Request(ApprovalDecision.DROPPED, "no thanks", None))
        assert exchange is not None
        assert not exchange.agreed
        assert exchange.similarity == 0.0

    def test_an_undecided_draft_is_not_a_data_point(self) -> None:
        """Counting it either way would let an unread inbox move the
        promotion number."""
        assert score(_Request(None, "waiting", None)) is None


class TestTheRate:
    async def _report(self, tmp_path: Path, outcomes: list[tuple[str, str | None]]):
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        received = await channel.channels.receive(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            raw_payload=inbound_payload(peer_id=PEER),
        )
        thread_id = received.value.thread.id
        for index, (decision, sent) in enumerate(outcomes):
            request = await autonomy.approvals.create(
                zone_id=stack.manager.zone_id,
                subject_id=f"task-{index}",
                autonomy_level="L1",
                draft_text="the draft",
                correlation_id=f"c{index}",
                thread_id=thread_id,
            )
            await autonomy.approvals.decide(
                request.id, decision=decision, decided_by="owner", sent_text=sent
            )
        report = await autonomy.shadow.evaluate(stack.manager.zone_id, PEER)
        return stack, autonomy, report

    async def test_all_verbatim_is_one(self, tmp_path: Path) -> None:
        stack, _, report = await self._report(
            tmp_path, [(ApprovalDecision.SENT, "the draft")] * 4
        )
        try:
            assert report.agreement_rate == 1.0
            assert report.sample_size == 4
        finally:
            await stack.close()

    async def test_a_mix_is_the_verbatim_fraction(self, tmp_path: Path) -> None:
        stack, _, report = await self._report(
            tmp_path,
            [
                (ApprovalDecision.SENT, "the draft"),
                (ApprovalDecision.SENT, "the draft"),
                (ApprovalDecision.SENT, "something else entirely"),
                (ApprovalDecision.DROPPED, None),
            ],
        )
        try:
            assert report.agreement_rate == 0.5
            assert report.edited == 1
            assert report.dropped == 1
        finally:
            await stack.close()

    async def test_no_exchanges_is_zero_not_one(self, tmp_path: Path) -> None:
        """An unmeasured peer must never look like a perfect one — that
        is the difference between earned and granted by absence of
        evidence."""
        stack, _, report = await self._report(tmp_path, [])
        try:
            assert report.agreement_rate == 0.0
            assert report.sample_size == 0
        finally:
            await stack.close()

    async def test_another_peers_drafts_do_not_count(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        try:
            other = await channel.channels.receive(
                zone_id=stack.manager.zone_id,
                channel=ChannelName.TELEGRAM,
                raw_payload=inbound_payload(
                    thread_id="chat-2", message_id="x", peer_id="peer-2"
                ),
            )
            request = await autonomy.approvals.create(
                zone_id=stack.manager.zone_id,
                subject_id="t",
                autonomy_level="L1",
                draft_text="d",
                correlation_id="c",
                thread_id=other.value.thread.id,
            )
            await autonomy.approvals.decide(
                request.id, decision=ApprovalDecision.SENT, decided_by="owner", sent_text="d"
            )
            report = await autonomy.shadow.evaluate(stack.manager.zone_id, PEER)
            assert report.sample_size == 0
        finally:
            await stack.close()


class TestThePromotionGate:
    async def _seeded(self, tmp_path: Path, outcomes: list[tuple[str, str | None]]):
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(
            stack,
            channel,
            autonomy=replace(
                DEFAULT_CONFIG.autonomy, disclosure_enabled=False, shadow_days=7
            ),
        )
        received = await channel.channels.receive(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            raw_payload=inbound_payload(peer_id=PEER),
        )
        record = await autonomy.peers.seed(
            zone_id=stack.manager.zone_id,
            channel=str(ChannelName.TELEGRAM),
            peer_id=PEER,
            tier=PeerTier.A,
        )
        # The shadow period is already behind us; the question under test
        # is the measurement, not the calendar.
        await autonomy.peers.start_shadow(record.id, LONG_AGO)
        for index, (decision, sent) in enumerate(outcomes):
            request = await autonomy.approvals.create(
                zone_id=stack.manager.zone_id,
                subject_id=f"task-{index}",
                autonomy_level="L1",
                draft_text="the draft",
                correlation_id=f"c{index}",
                thread_id=received.value.thread.id,
            )
            await autonomy.approvals.decide(
                request.id, decision=decision, decided_by="owner", sent_text=sent
            )
        return stack, autonomy

    async def test_a_fixture_set_that_should_promote(self, tmp_path: Path) -> None:
        """24 exchanges, 23 verbatim — 95.8%, over both thresholds."""
        outcomes = [(ApprovalDecision.SENT, "the draft")] * 23 + [
            (ApprovalDecision.DROPPED, None)
        ]
        stack, autonomy = await self._seeded(tmp_path, outcomes)
        try:
            await autonomy.shadow.refresh(stack.manager.zone_id)

            record = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert record is not None
            assert record.sample_size == 24
            assert record.shadow_complete(
                datetime.now(UTC), threshold=0.90, min_exchanges=20
            )

            changed = stack.recorder.of_type(GovernanceEvent.LEVEL_CHANGED)
            assert len(changed) == 1
            assert changed[0].payload["promotable"] is True
        finally:
            await stack.close()

    async def test_a_fixture_set_that_should_not_promote_enough_samples_low_rate(
        self, tmp_path: Path
    ) -> None:
        """25 exchanges, 20 verbatim — 80%, under the threshold."""
        outcomes = [(ApprovalDecision.SENT, "the draft")] * 20 + [
            (ApprovalDecision.SENT, "no, let's do it differently")
        ] * 5
        stack, autonomy = await self._seeded(tmp_path, outcomes)
        try:
            await autonomy.shadow.refresh(stack.manager.zone_id)

            record = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert record is not None
            assert not record.shadow_complete(
                datetime.now(UTC), threshold=0.90, min_exchanges=20
            )
            assert stack.recorder.of_type(GovernanceEvent.LEVEL_CHANGED) == []
        finally:
            await stack.close()

    async def test_a_perfect_rate_over_too_few_exchanges_does_not_promote(
        self, tmp_path: Path
    ) -> None:
        """100% of five is not evidence. Both thresholds, not either."""
        stack, autonomy = await self._seeded(
            tmp_path, [(ApprovalDecision.SENT, "the draft")] * 5
        )
        try:
            await autonomy.shadow.refresh(stack.manager.zone_id)
            record = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert record is not None
            assert record.agreement_rate == 1.0
            assert not record.shadow_complete(
                datetime.now(UTC), threshold=0.90, min_exchanges=20
            )
        finally:
            await stack.close()

    async def test_promotion_is_announced_once_not_on_every_refresh(
        self, tmp_path: Path
    ) -> None:
        """An event that fires when nothing changed is one an operator
        learns to ignore."""
        outcomes = [(ApprovalDecision.SENT, "the draft")] * 22
        stack, autonomy = await self._seeded(tmp_path, outcomes)
        try:
            await autonomy.shadow.refresh(stack.manager.zone_id)
            await autonomy.shadow.refresh(stack.manager.zone_id)
            assert len(stack.recorder.of_type(GovernanceEvent.LEVEL_CHANGED)) == 1
        finally:
            await stack.close()


class TestStartingTheClock:
    async def test_seeding_tier_a_starts_the_shadow_period(self, tmp_path: Path) -> None:
        """Without this, shadow_until stays NULL and a whitelisted peer
        can never become autonomous — a safe failure, and still a broken
        mechanism."""
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        try:
            record = await autonomy.peers.seed(
                zone_id=stack.manager.zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id=PEER,
                tier=PeerTier.A,
            )
            assert record.shadow_until is None
            await autonomy.shadow.start_shadow(record)

            refreshed = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert refreshed is not None and refreshed.shadow_until is not None
        finally:
            await stack.close()

    async def test_it_does_not_restart_an_existing_period(self, tmp_path: Path) -> None:
        """A restart re-enters this path; a deadline that moved forward
        each time would make shadow mode unfinishable."""
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        try:
            record = await autonomy.peers.seed(
                zone_id=stack.manager.zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id=PEER,
                tier=PeerTier.A,
            )
            await autonomy.shadow.start_shadow(record)
            first = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert first is not None
            await autonomy.shadow.start_shadow(first)
            second = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), PEER
            )
            assert second is not None
            assert second.shadow_until == first.shadow_until
        finally:
            await stack.close()

    async def test_tier_b_gets_no_shadow_clock(self, tmp_path: Path) -> None:
        """Shadow mode gates promotion to L3, and B is capped at L2 by
        the table anyway."""
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        try:
            record = await autonomy.peers.seed(
                zone_id=stack.manager.zone_id,
                channel=str(ChannelName.TELEGRAM),
                peer_id="peer-b",
                tier=PeerTier.B,
            )
            await autonomy.shadow.start_shadow(record)
            refreshed = await autonomy.peers.get(
                stack.manager.zone_id, str(ChannelName.TELEGRAM), "peer-b"
            )
            assert refreshed is not None and refreshed.shadow_until is None
        finally:
            await stack.close()
