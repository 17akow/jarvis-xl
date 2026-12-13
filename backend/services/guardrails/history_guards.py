"""The two guardrails defined over history rather than text (§8 rows 8-9).

``DuplicateGuard`` and ``QuotaGuard`` cannot be pure functions of a
string: one asks "have I said this recently", the other "have I said too
much". Both read ``channel_messages`` through the manager-owned
repository rather than reaching for storage themselves — an agent-adjacent
service that opened a database connection would be the exact boundary
violation PROJECT_RULES §13 exists to stop.

**Why these two are blocking and demoting respectively**, which is not
obvious from their shared Medium severity:

- A duplicate is *blocked*. Sending the same sentence twice is never the
  intended outcome, and there is nothing for a human to approve — the
  right fix is a different message, not a signature on this one.
- An exceeded quota *demotes*. The message is fine; the pace is not.
  §7.3 point 5 says exceeding a cap "demotes the surface to L2
  automatically until reset", which is a rate control, not a veto.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from backend.core.interfaces import (
    ChannelName,
    GuardrailCandidate,
    GuardrailDirection,
    GuardrailResult,
    IGuardrail,
    RiskFlag,
    Severity,
)
from backend.managers.channels.repositories import MessageRepository
from backend.services.guardrails.text_guards import PASSED, normalize

SIMILARITY_THRESHOLD = 0.92
"""How alike two messages must be to count as "near-identical" (§8 row
8). Exact equality would be trivially evaded by a trailing emoji, and a
low threshold would block a legitimate follow-up that happens to share
its opening. 0.92 catches rewordings while leaving genuinely different
replies alone; the tests pin both ends."""


class DuplicateGuard(IGuardrail):
    """Blocks a near-identical repeat send within a window."""

    def __init__(
        self,
        messages: MessageRepository,
        *,
        window_seconds: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        threshold: float = SIMILARITY_THRESHOLD,
    ) -> None:
        self._messages = messages
        self._window = timedelta(seconds=window_seconds)
        self._clock = clock
        self._threshold = threshold

    def name(self) -> str:
        return "DuplicateGuard"

    def severity(self) -> Severity:
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        if candidate.thread_id is None:
            # Nothing to compare against. Passing is correct rather than
            # generous: a candidate with no thread has no history, and
            # inventing a failure would block the first message ever sent.
            return PASSED
        now = candidate.at or self._clock()
        previous = await self._messages.recent_outbound_bodies(
            thread_id=candidate.thread_id, since=now - self._window
        )
        current = normalize(candidate.text)
        if not current:
            return PASSED
        for body in previous:
            ratio = difflib.SequenceMatcher(None, current, normalize(body)).ratio()
            if ratio >= self._threshold:
                return GuardrailResult(
                    passed=False,
                    reason=f"near-identical to a message sent within the window ({ratio:.2f})",
                    flag=RiskFlag.DUPLICATE,
                )
        return PASSED


class QuotaGuard(IGuardrail):
    """Demotes the surface once a §7.3 point 5 cap is reached.

    Three caps, because §7.3 names three and they fail differently. A
    per-peer hourly cap catches one conversation running away. A per-zone
    hourly cap catches ten conversations each behaving reasonably and
    together producing a burst nobody asked for — which a per-peer cap
    cannot see. A daily cap catches the slow version of the same thing.

    The demotion is **transient by the spec's own wording** ("demotes the
    surface to L2 automatically until reset", §26.3). No tier row is
    written: the count falls as the window rolls and the demotion lifts
    itself. Persisting it would need an un-demotion step §7.3 never
    provides, and would turn a rate control into a permanent penalty.
    """

    def __init__(
        self,
        messages: MessageRepository,
        *,
        max_per_peer_hour: int,
        max_per_zone_hour: int | None = None,
        max_per_zone_day: int | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._messages = messages
        self._max_per_peer_hour = max_per_peer_hour
        self._max_per_zone_hour = max_per_zone_hour
        self._max_per_zone_day = max_per_zone_day
        self._clock = clock

    def name(self) -> str:
        return "QuotaGuard"

    def severity(self) -> Severity:
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        now = candidate.at or self._clock()
        sent = await self._messages.count_outbound_since(
            channel=ChannelName(candidate.channel),
            peer_id=candidate.peer_id,
            since=now - timedelta(hours=1),
        )
        if sent >= self._max_per_peer_hour:
            return self._breach(
                f"{sent} messages already sent to this peer in the last hour "
                f"(cap {self._max_per_peer_hour})"
            )

        if self._max_per_zone_hour is not None:
            zone_hour = await self._messages.count_outbound_in_zone_since(
                zone_id=candidate.zone_id, since=now - timedelta(hours=1)
            )
            if zone_hour >= self._max_per_zone_hour:
                return self._breach(
                    f"{zone_hour} messages sent zone-wide in the last hour "
                    f"(cap {self._max_per_zone_hour})"
                )

        if self._max_per_zone_day is not None:
            zone_day = await self._messages.count_outbound_in_zone_since(
                zone_id=candidate.zone_id, since=now - timedelta(days=1)
            )
            if zone_day >= self._max_per_zone_day:
                return self._breach(
                    f"{zone_day} messages sent zone-wide in the last day "
                    f"(cap {self._max_per_zone_day})"
                )
        return PASSED

    @staticmethod
    def _breach(reason: str) -> GuardrailResult:
        return GuardrailResult(passed=False, reason=reason, flag=RiskFlag.QUOTA_EXCEEDED)
