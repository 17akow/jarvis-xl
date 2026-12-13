"""Cowork Zone types — import surface, plus the board's retry policy.

**Where the DTOs actually live, and why.** The phase brief asked for the
typed DTOs (``CoworkTask``, ``ZoneState``, ``ZoneStatus``,
``TaskResult``, and the status/type/priority enums) here. They are
defined in ``backend/core/interfaces.py`` instead, and re-exported from
this module.

The reason is dependency direction, not taste. DIRECTORY_STRUCTURE.md
§14 fixes the allowed order as ``API -> Managers -> Services ->
Interfaces -> Providers -> Infrastructure``, and "reverse dependencies
are prohibited". These DTOs appear in ``ICoworkZone``'s signatures, so
defining them under ``backend/managers/`` would force
``backend/core/interfaces.py`` to import from a manager — exactly the
inversion the rule forbids. It is also how every other subsystem in this
codebase is arranged: ``IWorkflow`` sits with ``WorkflowDefinition``,
``ITool`` with ``ToolResult``, ``IKnowledge`` with ``KnowledgeChunk``.

So this module is the cowork package's single import site — code inside
the package imports types from here rather than reaching into
``backend.core.interfaces`` directly — and it owns the one piece of
board policy that appears in no interface signature: the retry backoff
schedule.

Spec ambiguities resolved in the contract types themselves (each is
flagged in its own docstring in ``backend/core/interfaces.py``):
priority bands are never enumerated in the spec; ``created`` vs
``queued`` is never explained; ``escalated`` is terminal in this phase
because approvals are a non-goal; and ``available_at`` /
``paused_reason`` are columns §10 omits but §5.2 / §4.1 require.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from backend.core.interfaces import (
    DEFAULT_LEASE_SECONDS,
    DEFAULT_MAX_ATTEMPTS,
    BoardSnapshot,
    CoworkErrorCode,
    CoworkMember,
    CoworkTask,
    HealthReport,
    PeerTier,
    SurfaceLock,
    TaskPriority,
    TaskResult,
    TaskStatus,
    TaskSubmission,
    TaskType,
    ZoneRunState,
    ZoneState,
    ZoneStatus,
)

# ---------------------------------------------------------------------------
# Retry policy — board-internal, in no interface signature.
# ---------------------------------------------------------------------------

RETRY_BASE_SECONDS = 5
RETRY_MAX_SECONDS = 300
"""Exponential backoff bounds: ``min(BASE * 2 ** (attempt - 1), MAX)``,
giving 5s, 10s, 20s, 40s, ... capped at 5 minutes.

Neither value appears anywhere in the spec. §5.2 requires
``failed -> retry (backoff) -> queued`` and EVENT_SYSTEM.md §19 says
retries use exponential backoff, but no base, multiplier or ceiling is
given. The base is short enough that a transient blip recovers inside a
single worker poll; the ceiling stops a repeatedly-failing task from
drifting into hours of silence, which from the UI is indistinguishable
from a wedged board."""


def backoff_seconds(attempt: int) -> int:
    """Delay before attempt number ``attempt`` may run.

    ``attempt`` is 1-based: the delay after the first failure is
    ``RETRY_BASE_SECONDS``. Values below 1 are treated as 1, so a caller
    passing a zeroed counter gets the base delay rather than a
    fractional one.
    """
    exponent = max(attempt, 1) - 1
    # Cap the exponent before shifting: a pathological counter would
    # otherwise build a huge int long before min() sees it.
    if exponent > 32:
        return RETRY_MAX_SECONDS
    # Shift rather than ``2 ** exponent``: the shift is unambiguously
    # int, where ``**`` widens to Any under strict typing.
    return min(RETRY_BASE_SECONDS * (1 << exponent), RETRY_MAX_SECONDS)


__all__ = [
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_MAX_ATTEMPTS",
    "RETRY_BASE_SECONDS",
    "RETRY_MAX_SECONDS",
    "BoardSnapshot",
    "CoworkErrorCode",
    "CoworkMember",
    "CoworkTask",
    "HealthReport",
    "SurfaceLock",
    "TaskPriority",
    "TaskResult",
    "TaskStatus",
    "TaskSubmission",
    "TaskType",
    "ZoneRunState",
    "ZoneState",
    "ZoneStatus",
    "backoff_seconds",
]


# ---------------------------------------------------------------------------
# Governance records (Phase 2a). In no interface signature, so they live
# with the manager that owns their tables — the same placement rule that
# put ChannelThread in the channels package.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PeerTierRecord:
    """One row of ``peer_tiers`` (COWORK_ZONE.md §10).

    Holds both the *granted* tier and the *measured* state behind
    §7.3 point 7's promotion gate, because separating them would let a
    reader believe the tier alone decides anything. It does not: a Tier A
    peer whose shadow period has not elapsed, or whose agreement rate has
    not cleared the threshold, is still governed at L1.
    """

    id: str
    zone_id: str
    channel: str
    peer_id: str
    tier: PeerTier
    created_at: datetime
    updated_at: datetime
    shadow_until: datetime | None = None
    """When the shadow period ends. ``None`` on a freshly seeded row
    means the clock has not started — which is *not* the same as
    "finished", and the policy treats it as unfinished."""

    agreement_rate: float | None = None
    sample_size: int = 0
    notes: str | None = None

    def shadow_complete(self, now: datetime, *, threshold: float, min_exchanges: int) -> bool:
        """Whether this peer has earned promotion (§7.3 point 7).

        All three conditions, not any of them: the period has elapsed,
        enough exchanges were observed, and the measured agreement clears
        the threshold. A missing rate is a failure rather than a pass —
        "we never measured" and "we measured and it was fine" must not
        resolve the same way.
        """
        if self.shadow_until is None or now < self.shadow_until:
            return False
        if self.sample_size < min_exchanges:
            return False
        return self.agreement_rate is not None and self.agreement_rate >= threshold
