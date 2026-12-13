"""Policy Engine decision table (Phase 2B, Task 3/8). Pure, no I/O — the
security-critical decisions have nowhere to hide.
"""

from __future__ import annotations

import pytest

from backend.core.interfaces import RiskTier
from backend.security.policy import PolicyAction, decide


class TestTierDecisions:
    @pytest.mark.parametrize(
        ("tier", "expected"),
        [
            (RiskTier.L0_READ_ONLY, PolicyAction.ALLOW),
            (RiskTier.L1_REVERSIBLE, PolicyAction.ALLOW),
            (RiskTier.L2_DESTRUCTIVE, PolicyAction.REQUIRE_APPROVAL),
            (RiskTier.L3_SENSITIVE, PolicyAction.REQUIRE_APPROVAL),
        ],
    )
    def test_unblocked_tier_maps_to_expected_action(
        self, tier: RiskTier, expected: PolicyAction
    ) -> None:
        assert decide(tier=tier, blocked_reason=None).action is expected


class TestBlocklistWinsFirst:
    @pytest.mark.parametrize(
        "tier",
        [
            RiskTier.L0_READ_ONLY,
            RiskTier.L1_REVERSIBLE,
            RiskTier.L2_DESTRUCTIVE,
            RiskTier.L3_SENSITIVE,
        ],
    )
    def test_blocked_is_deny_regardless_of_tier(self, tier: RiskTier) -> None:
        """The blocklist is checked FIRST and wins over every tier — even
        an L0 read of a blocked path is DENY, never ALLOW, and (crucially)
        a blocked L2/L3 is DENY, never REQUIRE_APPROVAL. That last point is
        what makes a blocked op un-approvable.
        """
        decision = decide(tier=tier, blocked_reason="reading ~/.ssh is never allowed")
        assert decision.action is PolicyAction.DENY
        assert decision.reason == "reading ~/.ssh is never allowed"

    def test_blocked_never_becomes_require_approval(self) -> None:
        for tier in RiskTier:
            decision = decide(tier=tier, blocked_reason="blocked")
            assert decision.action is not PolicyAction.REQUIRE_APPROVAL
            assert decision.action is not PolicyAction.ALLOW
