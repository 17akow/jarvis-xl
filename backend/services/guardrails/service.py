"""GuardrailService — the mandatory pre-send pipeline (§8).

Ordered and fail-closed. §8's sentence is unambiguous: "If any guardrail
errors, the verdict is **block** — never 'pass on error'." That is this
module's obligation, not each guard's, and it is why guards are allowed
to be simple: a guard may raise, and the runner turns that into a failed
check with a ``CRITICAL`` severity rather than letting it propagate.

**Why the runner catches rather than each guard.** If every guard had to
be individually defensive, "fail closed" would hold only as long as every
future guard remembered to be. Here it holds because the one component
that calls them cannot be bypassed — a new guard that throws on its first
adversarial input blocks the send, which is the correct behaviour it
would otherwise have had to implement itself.

**Every check is recorded, passing ones included.** §10's
``guardrail_events`` and §7.3 point 9's audit exist to reconstruct an
incident, and "which checks ran and passed" is exactly what you need to
know when asking why something got through. Recording only failures would
leave a disabled guard indistinguishable from a satisfied one.

**The pipeline does not decide autonomy.** It returns what it saw. Rows
4, 5, 6 and 9 of §8 demote rather than block, and demotion is
``AutonomyPolicyService``'s call — so the outcome carries flags, and the
policy reads them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from backend.core.interfaces import (
    GuardrailCandidate,
    GuardrailDirection,
    GuardrailResult,
    IGuardrail,
    RiskFlag,
    Severity,
)

logger = logging.getLogger(__name__)

BLOCKING_SEVERITIES = frozenset({Severity.CRITICAL, Severity.HIGH})
"""§8's action column: Critical and High rows block or demote outright;
Medium rows are advisory to the policy. The distinction lives here rather
than in each guard so the table can be read in one place."""


@dataclass(frozen=True, slots=True)
class GuardrailCheck:
    """One guard's outcome, kept alongside who produced it."""

    guardrail: str
    severity: Severity
    result: GuardrailResult

    @property
    def passed(self) -> bool:
        return self.result.passed


@dataclass(frozen=True, slots=True)
class GuardrailOutcome:
    """What the whole pipeline saw for one candidate."""

    checks: tuple[GuardrailCheck, ...] = ()
    text: str = ""
    """The candidate after any mutations were applied. Unchanged when no
    guard proposed one."""

    flags: frozenset[RiskFlag] = field(default_factory=frozenset)

    @property
    def failures(self) -> tuple[GuardrailCheck, ...]:
        return tuple(check for check in self.checks if not check.passed)

    @property
    def passed(self) -> bool:
        """True when nothing failed at all.

        Note what this does *not* mean: a pipeline whose only failure was
        a Medium-severity demotion still reports ``False`` here, and the
        caller must consult the policy to learn that a draft may still be
        offered for approval. Collapsing that into a boolean is how a
        demotion silently becomes a block.
        """
        return not self.failures

    def as_records(self) -> tuple[dict[str, object], ...]:
        """Serializable form, for the audit row and the events table."""
        return tuple(
            {
                "guardrail": check.guardrail,
                "severity": str(check.severity),
                "passed": check.passed,
                "reason": check.result.reason,
            }
            for check in self.checks
        )


class GuardrailService:
    """Runs the configured guards, in order, over one candidate."""

    def __init__(
        self,
        guards: Sequence[IGuardrail],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._guards = tuple(guards)
        self._clock = clock

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(guard.name() for guard in self._guards)

    async def run(self, candidate: GuardrailCandidate) -> GuardrailOutcome:
        """Evaluate every guard that applies to this candidate's direction.

        Runs all of them rather than stopping at the first failure. A
        short-circuit would be faster and would hide the second problem —
        and an operator reading an audit row after an incident wants the
        whole picture, not the first thing that happened to be checked.
        """
        checks: list[GuardrailCheck] = []
        flags: set[RiskFlag] = set()
        text = candidate.text

        for guard in self._guards:
            if candidate.direction not in guard.applies_to():
                continue
            current = GuardrailCandidate(
                text=text,
                direction=candidate.direction,
                zone_id=candidate.zone_id,
                channel=candidate.channel,
                peer_id=candidate.peer_id,
                thread_id=candidate.thread_id,
                at=candidate.at or self._clock(),
            )
            result = await self._run_one(guard, current)
            checks.append(
                GuardrailCheck(
                    guardrail=guard.name(), severity=guard.severity(), result=result
                )
            )
            if result.flag is not None:
                flags.add(result.flag)
            if result.mutation is not None:
                # A mutation is applied immediately so later guards see
                # the text that would actually be sent — checking the
                # pre-mutation string would validate a message nobody
                # ever writes.
                text = result.mutation

        return GuardrailOutcome(checks=tuple(checks), text=text, flags=frozenset(flags))

    async def _run_one(
        self, guard: IGuardrail, candidate: GuardrailCandidate
    ) -> GuardrailResult:
        """Call one guard, converting any exception into a blocking failure.

        §8's "never pass on error", implemented once. The flag is
        ``INJECTION`` — the most restrictive available — deliberately: a
        guard that crashed tells us nothing about *what* was wrong, so
        the safe reading is the one that denies rather than demotes.
        """
        try:
            return await guard.check(candidate)
        except Exception as exc:
            logger.exception(
                "guardrail raised; treating as a block",
                extra={"event": "GuardrailErrored", "guardrail": guard.name()},
            )
            return GuardrailResult(
                passed=False,
                reason=f"{guard.name()} raised {type(exc).__name__}; failing closed",
                flag=RiskFlag.INJECTION,
            )


def blocking_failures(outcome: GuardrailOutcome) -> tuple[GuardrailCheck, ...]:
    """Failures whose severity means the candidate cannot be sent as-is."""
    return tuple(
        check for check in outcome.failures if check.severity in BLOCKING_SEVERITIES
    )


__all__ = [
    "BLOCKING_SEVERITIES",
    "GuardrailCheck",
    "GuardrailDirection",
    "GuardrailOutcome",
    "GuardrailService",
    "blocking_failures",
]
