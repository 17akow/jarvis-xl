"""AutonomyPolicyService (COWORK_ZONE.md §3.4, §7.2, §7.3).

§7.2 is a table. This file asserts every cell of it, plus every rule in
§7.3 that can lower a cell's answer. The expectations are written as
literals rather than derived from the configuration under test: a test
that reads `config.levels[tier]` and asserts the result equals it would
pass against any implementation that returned the configured value and
skipped every §7.3 constraint — which is the whole safety envelope.

The one invariant worth holding in mind while reading: nothing in the
policy may raise a level. Every rule is a floor. So the interesting
tests are not "does the table work" but "does each constraint still
apply when the table says the peer is trusted".
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from config.cowork import DEFAULT_CONFIG, AutonomyConfig
from tests.fixtures.cowork_harness import open_stack

from backend.core.interfaces import (
    ActionContext,
    AutonomyLevel,
    AutonomyVerdict,
    ConversationKind,
    PeerTier,
    RiskFlag,
)
from backend.managers.cowork.repositories import PeerTierRepository
from backend.services.autonomy import AutonomyPolicyService

NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)
LONG_AGO = NOW - timedelta(days=30)


class Fixture:
    """A policy service over a real database, with a frozen clock."""

    def __init__(self, stack, peers: PeerTierRepository, policy: AutonomyPolicyService) -> None:
        self.stack = stack
        self.peers = peers
        self.policy = policy

    @property
    def zone_id(self) -> str:
        return self.stack.manager.zone_id

    async def grant(
        self,
        peer_id: str,
        tier: PeerTier,
        *,
        shadow_until: datetime | None = None,
        agreement_rate: float | None = None,
        sample_size: int = 0,
    ) -> None:
        record = await self.peers.seed(
            zone_id=self.zone_id, channel="telegram", peer_id=peer_id, tier=tier
        )
        if shadow_until is not None:
            await self.peers.start_shadow(record.id, shadow_until)
        if agreement_rate is not None or sample_size:
            await self.peers.record_measurement(
                record.id, agreement_rate=agreement_rate or 0.0, sample_size=sample_size
            )

    async def evaluate(
        self,
        peer_id: str = "peer-1",
        *,
        action_type: str = "reply",
        kind: ConversationKind = ConversationKind.DIRECT,
        flags: tuple[RiskFlag, ...] = (),
    ):
        return await self.policy.evaluate(
            ActionContext(
                zone_id=self.zone_id,
                channel="telegram",
                peer_id=peer_id,
                action_type=action_type,
                payload_class="text",
                risk_flags=tuple(str(flag) for flag in flags),
                conversation_kind=kind,
            )
        )


@pytest.fixture
async def fixture(tmp_path: Path, request):
    config: AutonomyConfig = getattr(request, "param", DEFAULT_CONFIG.autonomy)
    stack = await open_stack(tmp_path)
    peers = PeerTierRepository(stack.db)
    policy = AutonomyPolicyService(config=config, peers=peers, clock=lambda: NOW)
    try:
        yield Fixture(stack, peers, policy)
    finally:
        await stack.close()


async def _promoted(fixture: Fixture, peer_id: str = "peer-1") -> None:
    """A Tier A peer that has actually earned L3 — shadow elapsed, enough
    exchanges, agreement above threshold."""
    await fixture.grant(
        peer_id,
        PeerTier.A,
        shadow_until=LONG_AGO,
        agreement_rate=0.95,
        sample_size=25,
    )


class TestSection72Table:
    """Every cell of §7.2's Telegram rows."""

    async def test_tier_a_that_has_earned_it_is_l3(self, fixture: Fixture) -> None:
        await _promoted(fixture)
        decision = await fixture.evaluate()
        assert decision.level is AutonomyLevel.L3_AUTONOMOUS
        assert decision.verdict is AutonomyVerdict.ALLOW

    async def test_tier_b_is_l2(self, fixture: Fixture) -> None:
        await fixture.grant("peer-1", PeerTier.B)
        decision = await fixture.evaluate()
        assert decision.level is AutonomyLevel.L2_APPROVE
        assert decision.verdict is AutonomyVerdict.REQUIRE_APPROVAL

    async def test_an_unknown_peer_is_l1_and_never_auto_replies(
        self, fixture: Fixture
    ) -> None:
        """§7.2: "Never auto-replies to a stranger.\""""
        decision = await fixture.evaluate("never-seen")
        assert decision.level is AutonomyLevel.L1_SUGGEST
        assert decision.verdict is AutonomyVerdict.REQUIRE_APPROVAL

    async def test_a_group_is_l0(self, fixture: Fixture) -> None:
        decision = await fixture.evaluate(kind=ConversationKind.GROUP)
        assert decision.level is AutonomyLevel.L0_OBSERVE
        assert decision.verdict is AutonomyVerdict.DENY


class TestTheGroupOverrideBeatsTheTier:
    async def test_a_promoted_tier_a_peer_writing_in_a_group_is_still_l0(
        self, fixture: Fixture
    ) -> None:
        """The cell that would be wrong if tier were read first and the
        thread shape second."""
        await _promoted(fixture)
        decision = await fixture.evaluate(kind=ConversationKind.GROUP)
        assert decision.level is AutonomyLevel.L0_OBSERVE


class TestNoDefaultToAutonomous:
    """§7.3 point 1."""

    async def test_a_peer_with_no_row_never_reaches_l3(self, fixture: Fixture) -> None:
        decision = await fixture.evaluate("stranger")
        assert decision.level is not AutonomyLevel.L3_AUTONOMOUS

    async def test_evaluating_an_unknown_peer_creates_no_row(
        self, fixture: Fixture
    ) -> None:
        """A lookup that quietly inserted a row would make "there is no
        default to autonomous" untrue by construction later."""
        await fixture.evaluate("stranger")
        assert await fixture.peers.list_for_zone(fixture.zone_id) == ()


class TestShadowModeGate:
    """§7.3 point 7 — a granted tier is eligibility, not permission."""

    async def test_a_freshly_granted_tier_a_peer_runs_at_l1(
        self, fixture: Fixture
    ) -> None:
        await fixture.grant("peer-1", PeerTier.A)
        decision = await fixture.evaluate()
        assert decision.level is AutonomyLevel.L1_SUGGEST
        assert "shadow" in decision.reason

    async def test_an_unfinished_shadow_period_holds_at_l1(
        self, fixture: Fixture
    ) -> None:
        await fixture.grant(
            "peer-1",
            PeerTier.A,
            shadow_until=NOW + timedelta(days=1),
            agreement_rate=1.0,
            sample_size=100,
        )
        assert (await fixture.evaluate()).level is AutonomyLevel.L1_SUGGEST

    async def test_too_few_exchanges_holds_at_l1(self, fixture: Fixture) -> None:
        await fixture.grant(
            "peer-1", PeerTier.A, shadow_until=LONG_AGO, agreement_rate=1.0, sample_size=19
        )
        assert (await fixture.evaluate()).level is AutonomyLevel.L1_SUGGEST

    async def test_agreement_below_threshold_holds_at_l1(self, fixture: Fixture) -> None:
        await fixture.grant(
            "peer-1", PeerTier.A, shadow_until=LONG_AGO, agreement_rate=0.89, sample_size=50
        )
        assert (await fixture.evaluate()).level is AutonomyLevel.L1_SUGGEST

    async def test_exactly_at_the_threshold_promotes(self, fixture: Fixture) -> None:
        """>= 90%, not > 90%. Boundary asserted because an off-by-one here
        is the difference between an earned promotion and a denied one."""
        await fixture.grant(
            "peer-1", PeerTier.A, shadow_until=LONG_AGO, agreement_rate=0.90, sample_size=20
        )
        assert (await fixture.evaluate()).level is AutonomyLevel.L3_AUTONOMOUS

    async def test_never_measured_is_not_the_same_as_measured_fine(
        self, fixture: Fixture
    ) -> None:
        await fixture.grant("peer-1", PeerTier.A, shadow_until=LONG_AGO, sample_size=50)
        assert (await fixture.evaluate()).level is AutonomyLevel.L1_SUGGEST

    async def test_the_gate_does_not_apply_to_tier_b(self, fixture: Fixture) -> None:
        """Shadow mode gates promotion to L3. B is already capped at L2 by
        the table, so gating it again would be meaningless."""
        await fixture.grant("peer-1", PeerTier.B)
        assert (await fixture.evaluate()).level is AutonomyLevel.L2_APPROVE


class TestNoFirstContact:
    """§7.3 point 2."""

    async def test_a_non_reply_action_is_capped_at_l2_even_for_a_promoted_peer(
        self, fixture: Fixture
    ) -> None:
        await _promoted(fixture)
        decision = await fixture.evaluate(action_type="initiate")
        assert decision.level is AutonomyLevel.L2_APPROVE
        assert "not a reply" in decision.reason


class TestRiskFlags:
    async def test_a_denylist_topic_demotes_rather_than_blocks(
        self, fixture: Fixture
    ) -> None:
        """§8 row 4: "Demote to L2 (approval), do not block outright.\""""
        await _promoted(fixture)
        decision = await fixture.evaluate(flags=(RiskFlag.DENYLIST_TOPIC,))
        assert decision.level is AutonomyLevel.L2_APPROVE
        assert decision.verdict is AutonomyVerdict.REQUIRE_APPROVAL

    async def test_a_commitment_demotes(self, fixture: Fixture) -> None:
        await _promoted(fixture)
        assert (
            await fixture.evaluate(flags=(RiskFlag.COMMITMENT,))
        ).level is AutonomyLevel.L2_APPROVE

    async def test_exceeding_a_quota_demotes_the_surface(self, fixture: Fixture) -> None:
        """§7.3 point 5."""
        await _promoted(fixture)
        assert (
            await fixture.evaluate(flags=(RiskFlag.QUOTA_EXCEEDED,))
        ).level is AutonomyLevel.L2_APPROVE

    async def test_conflict_suppresses_the_auto_reply_to_l1(
        self, fixture: Fixture
    ) -> None:
        """§8 row 6. L1 rather than L2: a distressed message is exactly
        the one that should not be answered with a tap."""
        await _promoted(fixture)
        decision = await fixture.evaluate(flags=(RiskFlag.SENTIMENT_CONFLICT,))
        assert decision.level is AutonomyLevel.L1_SUGGEST

    @pytest.mark.parametrize(
        "flag",
        [RiskFlag.INJECTION, RiskFlag.SECRET_LEAK, RiskFlag.PII, RiskFlag.DUPLICATE],
    )
    async def test_blocking_flags_deny_outright(
        self, fixture: Fixture, flag: RiskFlag
    ) -> None:
        await _promoted(fixture)
        decision = await fixture.evaluate(flags=(flag,))
        assert decision.verdict is AutonomyVerdict.DENY
        assert str(flag) in decision.reason

    async def test_a_block_beats_a_demotion(self, fixture: Fixture) -> None:
        await _promoted(fixture)
        decision = await fixture.evaluate(
            flags=(RiskFlag.DENYLIST_TOPIC, RiskFlag.SECRET_LEAK)
        )
        assert decision.verdict is AutonomyVerdict.DENY

    async def test_an_unrecognised_flag_is_ignored_rather_than_raising(
        self, fixture: Fixture
    ) -> None:
        """A guardrail that could crash the policy by emitting a new flag
        name would be a way to bypass the policy. Ignoring is safe
        because every flag can only lower a level."""
        await _promoted(fixture)
        decision = await self_evaluate_with_raw_flag(fixture, "something_new")
        assert decision.level is AutonomyLevel.L3_AUTONOMOUS

    async def test_an_unrecognised_flag_does_not_mask_a_real_one(
        self, fixture: Fixture
    ) -> None:
        await _promoted(fixture)
        decision = await self_evaluate_with_raw_flag(
            fixture, "something_new", str(RiskFlag.SECRET_LEAK)
        )
        assert decision.verdict is AutonomyVerdict.DENY


async def self_evaluate_with_raw_flag(fixture: Fixture, *raw: str):
    return await fixture.policy.evaluate(
        ActionContext(
            zone_id=fixture.zone_id,
            channel="telegram",
            peer_id="peer-1",
            action_type="reply",
            payload_class="text",
            risk_flags=raw,
        )
    )


class TestNothingCanRaiseALevel:
    """The invariant that makes this module reviewable."""

    @pytest.mark.parametrize(
        "flags",
        [
            (),
            (RiskFlag.DENYLIST_TOPIC,),
            (RiskFlag.COMMITMENT,),
            (RiskFlag.SENTIMENT_CONFLICT,),
            (RiskFlag.QUOTA_EXCEEDED,),
            (RiskFlag.DENYLIST_TOPIC, RiskFlag.SENTIMENT_CONFLICT),
        ],
    )
    async def test_no_combination_of_flags_lifts_an_unknown_peer_above_l1(
        self, fixture: Fixture, flags: tuple[RiskFlag, ...]
    ) -> None:
        decision = await fixture.evaluate("stranger", flags=flags)
        assert decision.level in {AutonomyLevel.L0_OBSERVE, AutonomyLevel.L1_SUGGEST}

    @pytest.mark.parametrize(
        "flags",
        [
            (RiskFlag.DENYLIST_TOPIC,),
            (RiskFlag.SENTIMENT_CONFLICT,),
            (RiskFlag.QUOTA_EXCEEDED,),
        ],
    )
    async def test_no_flag_lifts_a_group_above_l0(
        self, fixture: Fixture, flags: tuple[RiskFlag, ...]
    ) -> None:
        decision = await fixture.evaluate(kind=ConversationKind.GROUP, flags=flags)
        assert decision.level is AutonomyLevel.L0_OBSERVE


class TestFailClosed:
    async def test_a_tier_with_no_configured_level_observes_rather_than_acts(
        self, tmp_path: Path
    ) -> None:
        """Startup validation rejects this configuration, so it can only
        arise from a programmatic caller. The safe reading of a
        configuration bug is "do nothing", never "do everything"."""
        stack = await open_stack(tmp_path)
        try:
            peers = PeerTierRepository(stack.db)
            broken = replace(DEFAULT_CONFIG.autonomy, levels={"B": "L2"})
            policy = AutonomyPolicyService(config=broken, peers=peers, clock=lambda: NOW)
            decision = await policy.evaluate(
                ActionContext(
                    zone_id=stack.manager.zone_id,
                    channel="telegram",
                    peer_id="whoever",
                    action_type="reply",
                    payload_class="text",
                )
            )
            assert decision.level is AutonomyLevel.L0_OBSERVE
            assert decision.verdict is AutonomyVerdict.DENY
        finally:
            await stack.close()


class TestDeterminism:
    async def test_the_same_context_gives_the_same_answer(self, fixture: Fixture) -> None:
        """§3.4: "Pure function over policy rows — deterministic". Not a
        tautology here: the clock is an input, and a policy that consulted
        the wall clock rather than the injected one would drift."""
        await _promoted(fixture)
        answers = {(await fixture.evaluate()).level for _ in range(5)}
        assert len(answers) == 1

    async def test_evaluation_writes_nothing(self, fixture: Fixture) -> None:
        """A component that both decides and records can quietly become
        one that decides because it recorded."""
        await _promoted(fixture, "peer-1")
        before = await fixture.peers.list_for_zone(fixture.zone_id)
        for _ in range(3):
            await fixture.evaluate(flags=(RiskFlag.DENYLIST_TOPIC,))
        after = await fixture.peers.list_for_zone(fixture.zone_id)
        assert [record.tier for record in before] == [record.tier for record in after]
        assert [record.sample_size for record in before] == [
            record.sample_size for record in after
        ]
