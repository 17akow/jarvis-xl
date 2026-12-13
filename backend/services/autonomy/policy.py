"""AutonomyPolicyService — how much a member may do unsupervised.

COWORK_ZONE.md §3.4: "Pure function over policy rows — deterministic,
unit-testable, never an LLM call." Every word of that is a constraint
this module keeps:

- **Deterministic.** Same context and same stored state, same answer.
  The only ambient input is the clock, and it is injectable.
- **Never an LLM call.** There is no provider here and no reason for
  one. A model deciding how much a model may do unsupervised is not a
  safety control.
- **Pure over rows.** It reads the peer's row and the configuration. It
  writes nothing — not the tier, not the measurement, not an audit row.
  A component that both decides and records can quietly become one that
  decides *because* it recorded.

**The shape of the answer.** A level is resolved by starting from
§7.2's table and then applying every constraint that can only lower it.
Nothing in this module can raise a level. That is the invariant worth
stating, because it is what makes the module reviewable: to convince
yourself the policy cannot over-permit, you do not have to trace the
order of the rules — you only have to check that each one is a floor,
never a lift.

**Guardrails observe, the policy decides.** §6.5 runs the guardrail pass
first and hands the result here as ``risk_flags``. That ordering is not
incidental: several §8 rows do not block, they *demote* (rows 4, 5 and
9), and a demotion is an autonomy outcome, not a guardrail one. The
guardrail says "this mentions money"; the policy says "then it does not
go out unsupervised".
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from config.cowork import AutonomyConfig

from backend.core.interfaces import (
    ActionContext,
    AutonomyDecision,
    AutonomyLevel,
    AutonomyVerdict,
    ConversationKind,
    IAutonomyPolicy,
    PeerTier,
    RiskFlag,
)
from backend.managers.cowork.models import PeerTierRecord
from backend.managers.cowork.repositories.peer_tiers import PeerTierRepository

# Ordering used to compare levels. §7.1 lists them ascending by how much
# the member may do alone, so "the more restrictive of two" is a min over
# this mapping.
_RANK: dict[AutonomyLevel, int] = {
    AutonomyLevel.L0_OBSERVE: 0,
    AutonomyLevel.L1_SUGGEST: 1,
    AutonomyLevel.L2_APPROVE: 2,
    AutonomyLevel.L3_AUTONOMOUS: 3,
}

BLOCKING_FLAGS = frozenset(
    {
        RiskFlag.INJECTION,
        RiskFlag.SECRET_LEAK,
        RiskFlag.PII,
        RiskFlag.DUPLICATE,
    }
)
"""§8 rows whose action is "block", not "demote". A blocked candidate
does not become a draft for the owner to approve — there is nothing to
approve, because the text itself is the problem. §7.3 point 4's
"token/OTP hard block in both directions" is this set, not the denylist."""

DEMOTING_FLAGS = frozenset(
    {
        RiskFlag.DENYLIST_TOPIC,
        RiskFlag.COMMITMENT,
        RiskFlag.QUOTA_EXCEEDED,
    }
)
"""§8 rows 4, 5 and 9, and §7.3 points 4 and 5: "demote to L2
(approval), do not block outright". The message is probably fine. It
just does not go out in the owner's name without them seeing it."""

SUPPRESSING_FLAGS = frozenset({RiskFlag.SENTIMENT_CONFLICT})
"""§8 row 6: "conflict/distress detected -> escalate to human, suppress
auto-reply". Suppressing the auto-reply means L1 — a draft the owner may
use — rather than L2's one-tap approve, because a distressed message is
exactly the one that should not be answered with a tap."""

REPLY_ACTION = "reply"
"""§7.3 point 2: "The agent never initiates a conversation at L3; it
only replies to an inbound message within an active thread window." Any
other action type is capped below L3 by that rule alone."""


class AutonomyPolicyService(IAutonomyPolicy):
    """Resolves the effective level and verdict for one action."""

    def __init__(
        self,
        *,
        config: AutonomyConfig,
        peers: PeerTierRepository,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._peers = peers
        self._clock = clock

    async def evaluate(self, context: ActionContext) -> AutonomyDecision:
        now = context.at or self._clock()
        tier, record = await self._resolve_tier(context)

        level = self._configured_level(tier)
        reasons = [f"tier={tier} -> {level}"]

        # §7.3 point 7. A granted Tier A is eligibility, not permission:
        # promotion is earned by measurement, so an unfinished shadow
        # period caps the peer at L1 regardless of the tier row.
        if (
            tier is PeerTier.A
            and record is not None
            and not record.shadow_complete(
                now,
                threshold=self._config.promotion_threshold,
                min_exchanges=self._config.promotion_min_exchanges,
            )
        ):
            level = self._floor(level, AutonomyLevel.L1_SUGGEST)
            reasons.append("shadow mode incomplete -> L1")

        # §7.3 point 2. Not a demotion of the peer — a property of the
        # action. Opening a conversation is never autonomous.
        if context.action_type != REPLY_ACTION:
            level = self._floor(level, AutonomyLevel.L2_APPROVE)
            reasons.append(f"action={context.action_type} is not a reply -> max L2")

        flags = self._flags(context)

        if flags & SUPPRESSING_FLAGS:
            level = self._floor(level, AutonomyLevel.L1_SUGGEST)
            reasons.append("sentiment flagged -> auto-reply suppressed")

        if flags & DEMOTING_FLAGS:
            level = self._floor(level, AutonomyLevel.L2_APPROVE)
            reasons.append(
                "demoting flags: " + ", ".join(sorted(str(f) for f in flags & DEMOTING_FLAGS))
            )

        if blocking := flags & BLOCKING_FLAGS:
            # Blocked outright. Not L0 — L0 is a *configured posture*
            # meaning "this surface is read-only", while this is one
            # specific candidate being refused. Conflating them would
            # make an audit row unable to distinguish "we do not reply in
            # groups" from "that reply tried to leak a token".
            return AutonomyDecision(
                verdict=AutonomyVerdict.DENY,
                level=level,
                reason="blocked: " + ", ".join(sorted(str(f) for f in blocking)),
            )

        return AutonomyDecision(
            verdict=self._verdict(level),
            level=level,
            reason="; ".join(reasons),
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _resolve_tier(
        self, context: ActionContext
    ) -> tuple[PeerTier, PeerTierRecord | None]:
        """The tier that governs this action, and the row behind it.

        A group overrides the sender's tier outright: §7.2 gives groups
        their own row, and a Tier A contact writing in a group is still a
        group. The row is still fetched, because a group message from a
        whitelisted peer should not silently lose the peer's history —
        but it does not raise the level.
        """
        record = await self._peers.get(context.zone_id, context.channel, context.peer_id)
        if context.conversation_kind is ConversationKind.GROUP:
            return PeerTier.GROUP, record
        if record is None:
            # §7.3 point 1: no row means no grant. Not an error, not an
            # insert — the unknown-peer level.
            return PeerTier.UNKNOWN, None
        return record.tier, record

    def _configured_level(self, tier: PeerTier) -> AutonomyLevel:
        configured = self._config.levels.get(str(tier))
        if configured is None:  # pragma: no cover - validation rejects this at startup
            # Fail closed. A tier with no configured level is a
            # configuration bug, and the safe reading of a bug is "do
            # nothing", never "do everything".
            return AutonomyLevel.L0_OBSERVE
        return AutonomyLevel(configured)

    @staticmethod
    def _floor(current: AutonomyLevel, ceiling: AutonomyLevel) -> AutonomyLevel:
        """The more restrictive of two levels. Never the less restrictive."""
        return current if _RANK[current] <= _RANK[ceiling] else ceiling

    @staticmethod
    def _flags(context: ActionContext) -> frozenset[RiskFlag]:
        """Parse the context's flags, ignoring anything unrecognised.

        Unrecognised flags are dropped rather than raising: the caller is
        a guardrail pipeline, and a pipeline that can crash the policy by
        emitting a new flag name would be a way to bypass the policy.
        Dropping is safe because every flag can only *lower* a level — an
        ignored flag means the policy is no more permissive than it would
        otherwise have been, only less informed.
        """
        known: set[RiskFlag] = set()
        for raw in context.risk_flags:
            try:
                known.add(RiskFlag(raw))
            except ValueError:
                continue
        return frozenset(known)

    @staticmethod
    def _verdict(level: AutonomyLevel) -> AutonomyVerdict:
        """§7.1's levels mapped onto §3.4's verdicts.

        L1 and L2 share ``REQUIRE_APPROVAL`` because both mean "a human
        decides before this reaches the peer"; they differ in what the
        human is being offered, which is what ``level`` carries. Reading
        the verdict alone is enough to know whether anything may be sent
        — which is the property a caller most needs to get right.
        """
        if level is AutonomyLevel.L3_AUTONOMOUS:
            return AutonomyVerdict.ALLOW
        if level is AutonomyLevel.L0_OBSERVE:
            return AutonomyVerdict.DENY
        return AutonomyVerdict.REQUIRE_APPROVAL
