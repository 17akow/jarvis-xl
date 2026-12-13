"""Shadow-mode evaluation and the promotion gate (COWORK_ZONE.md §7.3 point 7).

§7.3: "New L3 peers run 7 days at L1 with the draft logged next to what
the owner actually sent. Promotion to L3 requires a measured agreement
rate >= 90% over >= 20 exchanges. This makes autonomy an earned state
backed by data instead of a hopeful config flag."

**What agreement means here, and why it is binary.** An exchange agrees
only if the owner sent the draft *unchanged*. An edit counts as
disagreement, and so does a drop. That is stricter than a similarity
score would be, and it is the only measure that answers the question
being asked: promotion means the draft goes out verbatim with nobody
reading it, so "would you have sent exactly this?" is the question, and a
draft the owner had to fix is a draft that would have gone out wrong. The
similarity of each edit is still recorded, because "they changed one word
forty times" and "they rewrote it forty times" are different problems and
the rate alone cannot tell them apart.

**What this component does not do.** It does not run on a schedule and it
does not promote anyone on its own timetable. §18's exit criterion is a
production condition measured in calendar days; this is the mechanism
that computes it, proven against fixtures. Wiring it to a scheduler is an
operational step, deliberately not a Phase 2b deliverable.

**It also does not change a tier.** A peer seeded as Tier A is already
Tier A; what shadow mode gates is whether that tier *yields* L3, which
``PeerTierRecord.shadow_complete`` decides from the measurement this
writes. So promotion is a measurement becoming true, not a row being
rewritten — which means a peer whose agreement later falls back below the
threshold stops being autonomous without anyone having to demote them.
"""

from __future__ import annotations

import difflib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from config.cowork import AutonomyConfig

from backend.core.interfaces import IEventBus, PeerTier
from backend.events.types import GOVERNANCE_SOURCE, GovernanceEvent, make_event
from backend.managers.channels.repositories import ThreadRepository
from backend.managers.cowork.models import PeerTierRecord
from backend.managers.cowork.repositories.approvals import (
    ApprovalDecision,
    ApprovalRepository,
    ApprovalRequest,
)
from backend.managers.cowork.repositories.peer_tiers import PeerTierRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Exchange:
    """One draft and what the owner did with it."""

    approval_id: str
    agreed: bool
    similarity: float
    """1.0 when sent unchanged. For an edit, how much survived — recorded
    for diagnosis, never used by the gate."""

    decision: str


@dataclass(frozen=True, slots=True)
class AgreementReport:
    """What shadow mode measured for one peer."""

    peer_id: str
    exchanges: tuple[Exchange, ...]

    @property
    def sample_size(self) -> int:
        return len(self.exchanges)

    @property
    def agreement_rate(self) -> float:
        """Fraction sent unchanged. Zero exchanges is 0.0, not 1.0.

        An unmeasured peer must never look like a perfect one — that
        single line is the difference between "earned" and "granted by
        absence of evidence"."""
        if not self.exchanges:
            return 0.0
        return sum(1 for item in self.exchanges if item.agreed) / len(self.exchanges)

    @property
    def edited(self) -> int:
        return sum(
            1 for item in self.exchanges if not item.agreed and item.decision == "sent"
        )

    @property
    def dropped(self) -> int:
        return sum(1 for item in self.exchanges if item.decision == "dropped")


def score(request: ApprovalRequest) -> Exchange | None:
    """Turn one decided approval into an exchange, or ``None``.

    A request the owner has not answered is not a data point — it is a
    pending decision, and counting it either way would let an unread
    inbox move the promotion number.
    """
    if request.decision is None:
        return None
    sent_unchanged = (
        request.decision == ApprovalDecision.SENT and not request.was_edited
    )
    if request.decision == ApprovalDecision.SENT and request.sent_text is not None:
        similarity = difflib.SequenceMatcher(
            None, request.draft_text.strip(), request.sent_text.strip()
        ).ratio()
    else:
        similarity = 0.0
    return Exchange(
        approval_id=request.id,
        agreed=sent_unchanged,
        similarity=1.0 if sent_unchanged else similarity,
        decision=request.decision,
    )


class ShadowEvaluator:
    """Measures agreement per peer and records what it found."""

    def __init__(
        self,
        *,
        config: AutonomyConfig,
        approvals: ApprovalRepository,
        peers: PeerTierRepository,
        threads: ThreadRepository,
        events: IEventBus,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._approvals = approvals
        self._peers = peers
        self._threads = threads
        self._events = events
        self._clock = clock

    async def start_shadow(self, record: PeerTierRecord) -> None:
        """Start the clock for a peer that has none.

        Called when a Tier A row is seeded. Without it ``shadow_until``
        stays NULL forever and ``shadow_complete`` is permanently False —
        a peer granted Tier A would never become autonomous, which is a
        safe failure and still a broken mechanism.
        """
        if record.tier is not PeerTier.A or record.shadow_until is not None:
            return
        deadline = self._clock() + timedelta(days=self._config.shadow_days)
        await self._peers.start_shadow(record.id, deadline)

    async def evaluate(self, zone_id: str, peer_id: str) -> AgreementReport:
        """Measure one peer's agreement over every decided draft."""
        decided = await self._approvals.list_decided(zone_id)
        thread_ids = await self._thread_ids_for(zone_id, peer_id)
        exchanges = [
            scored
            for request in decided
            if request.thread_id in thread_ids
            for scored in (score(request),)
            if scored is not None
        ]
        return AgreementReport(peer_id=peer_id, exchanges=tuple(exchanges))

    async def refresh(self, zone_id: str) -> tuple[AgreementReport, ...]:
        """Measure every peer in the zone and write what was found.

        Publishes ``autonomy.level.changed`` only when a peer crosses
        from not-promotable to promotable. Publishing on every refresh
        would make the event mean "we looked", and a level-changed event
        that fires when nothing changed is one an operator learns to
        ignore.
        """
        reports: list[AgreementReport] = []
        for record in await self._peers.list_for_zone(zone_id):
            report = await self.evaluate(zone_id, record.peer_id)
            reports.append(report)

            was_promotable = self._promotable(record)
            await self._peers.record_measurement(
                record.id,
                agreement_rate=report.agreement_rate,
                sample_size=report.sample_size,
            )
            updated = await self._peers.get(zone_id, record.channel, record.peer_id)
            if updated is None:  # pragma: no cover - just written
                continue
            if not was_promotable and self._promotable(updated):
                await self._announce(updated, report)
        return tuple(reports)

    def _promotable(self, record: PeerTierRecord) -> bool:
        return record.tier is PeerTier.A and record.shadow_complete(
            self._clock(),
            threshold=self._config.promotion_threshold,
            min_exchanges=self._config.promotion_min_exchanges,
        )

    async def _thread_ids_for(self, zone_id: str, peer_id: str) -> set[str]:
        threads = await self._threads.list_threads(zone_id, limit=500)
        return {thread.id for thread in threads if thread.peer_id == peer_id}

    async def _announce(self, record: PeerTierRecord, report: AgreementReport) -> None:
        logger.info(
            "peer cleared shadow mode",
            extra={
                "event": "CoworkPeerPromoted",
                "peer_id": record.peer_id,
                "agreement_rate": report.agreement_rate,
                "sample_size": report.sample_size,
            },
        )
        await self._events.publish(
            make_event(
                GovernanceEvent.LEVEL_CHANGED,
                source=GOVERNANCE_SOURCE,
                payload={
                    "zone_id": record.zone_id,
                    "peer_id": record.peer_id,
                    "tier": str(record.tier),
                    "agreement_rate": round(report.agreement_rate, 4),
                    "sample_size": report.sample_size,
                    "promotable": True,
                },
                correlation_id=f"shadow:{record.id}",
            )
        )


def summarize(reports: Sequence[AgreementReport]) -> dict[str, dict[str, float | int]]:
    """Reports keyed by peer, for a digest or an operator command."""
    return {
        report.peer_id: {
            "agreement_rate": round(report.agreement_rate, 4),
            "sample_size": report.sample_size,
            "edited": report.edited,
            "dropped": report.dropped,
        }
        for report in reports
    }
