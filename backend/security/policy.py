"""The Policy Engine — the "Permission Validation" stage of TOOLS.md §3
(Agent -> Tool Manager -> Permission Validation -> Tool).

It answers one question, purely: given a tool operation's risk tier and
whether the security blocklist already flagged it, should this run,
require approval, or be refused? It performs NO I/O and executes
NOTHING — the Tool Manager (``backend/managers/tool_manager.py``) does
the path resolution / blocklist call beforehand and the dispatch
afterward. This mirrors 2A2's router/dispatch split: this module
decides, the manager acts.

Being pure and synchronous is deliberate: the whole decision table is
trivially unit-testable with no fixtures, no async, no filesystem — the
security-critical logic has nowhere to hide.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from backend.core.interfaces import RiskTier


class PolicyAction(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    action: PolicyAction
    reason: str


def decide(*, tier: RiskTier, blocked_reason: str | None) -> PolicyDecision:
    """Decide what to do with a planned tool operation. Fail closed.

    Order (fail closed, per the phase brief):
      1. Blocklist FIRST. If the plan carries a ``blocked_reason`` (set by
         the security blocklist during ``ITool.plan()``), the answer is
         DENY — full stop. A blocked operation can NEVER become
         REQUIRE_APPROVAL, so it can never be approved into running. This
         is what makes the boundary un-approvable (SECURITY.md §11/§22).
      2. Tier. L0/L1 auto-allow (logged); L2/L3 require explicit
         per-request approval (SECURITY.md §10 "Dangerous operations
         require user confirmation").

    Any tier value not explicitly handled falls through to
    REQUIRE_APPROVAL, not ALLOW — an unknown risk is treated as risky.
    """
    if blocked_reason is not None:
        return PolicyDecision(PolicyAction.DENY, blocked_reason)

    if tier in (RiskTier.L0_READ_ONLY, RiskTier.L1_REVERSIBLE):
        return PolicyDecision(PolicyAction.ALLOW, f"{tier.value} is auto-approved")

    if tier in (RiskTier.L2_DESTRUCTIVE, RiskTier.L3_SENSITIVE):
        return PolicyDecision(
            PolicyAction.REQUIRE_APPROVAL,
            f"{tier.value} requires explicit approval",
        )

    return PolicyDecision(  # pragma: no cover - defensive; enum is exhaustive above
        PolicyAction.REQUIRE_APPROVAL, "unknown risk tier — treated as requiring approval"
    )
