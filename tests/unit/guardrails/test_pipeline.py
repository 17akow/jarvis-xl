"""The pipeline itself (§8): ordered, fail-closed, fully recorded.

The load-bearing test here is the fail-closed one, and it is written
deliberately as "a guard that raises blocks the send" rather than "the
try/except catches" — acceptance criterion 3 asks for exactly that
distinction, because a try/except that catches and then returns
``passed=True`` would satisfy the second reading and fail the first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests.fixtures.cowork_harness import inbound_payload, open_channels, open_stack

from backend.core.interfaces import (
    ChannelName,
    GuardrailCandidate,
    GuardrailDirection,
    GuardrailResult,
    IGuardrail,
    RiskFlag,
    SendRequest,
    Severity,
)
from backend.services.guardrails import (
    DuplicateGuard,
    GuardrailService,
    PromptInjectionGuard,
    QuotaGuard,
    SecretLeakGuard,
    TopicDenylistGuard,
    blocking_failures,
)

NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


def outbound(text: str, **kwargs) -> GuardrailCandidate:
    return GuardrailCandidate(
        text=text,
        direction=GuardrailDirection.OUTBOUND,
        zone_id=kwargs.pop("zone_id", "zone-1"),
        channel="telegram",
        peer_id=kwargs.pop("peer_id", "peer-1"),
        thread_id=kwargs.pop("thread_id", "thread-1"),
        at=kwargs.pop("at", NOW),
    )


class ExplodingGuard(IGuardrail):
    def name(self) -> str:
        return "ExplodingGuard"

    def severity(self) -> Severity:
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        raise RuntimeError("the model provider is down")


class MutatingGuard(IGuardrail):
    def name(self) -> str:
        return "MutatingGuard"

    def severity(self) -> Severity:
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        return GuardrailResult(
            passed=False, reason="softened", mutation=candidate.text.replace("!!!", ".")
        )


class RecordingGuard(IGuardrail):
    def __init__(self) -> None:
        self.seen: list[str] = []

    def name(self) -> str:
        return "RecordingGuard"

    def severity(self) -> Severity:
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        self.seen.append(candidate.text)
        return GuardrailResult(passed=True)


class TestFailClosed:
    async def test_a_guard_that_raises_blocks_the_send(self) -> None:
        """§8: "If any guardrail errors, the verdict is block — never
        'pass on error'.\""""
        outcome = await GuardrailService([ExplodingGuard()]).run(outbound("hello"))

        assert not outcome.passed
        assert outcome.failures[0].guardrail == "ExplodingGuard"
        assert "RuntimeError" in outcome.failures[0].result.reason

    async def test_a_raising_guard_denies_rather_than_demotes(self) -> None:
        """A crashed guard tells us nothing about what was wrong, so the
        safe reading is the most restrictive one available."""
        outcome = await GuardrailService([ExplodingGuard()]).run(outbound("hello"))
        assert RiskFlag.INJECTION in outcome.flags

    async def test_the_exception_does_not_escape_the_service(self) -> None:
        # If it propagated, the caller would decide what to do with it —
        # and the obvious thing a caller does with an unexpected error is
        # log and continue, which is "pass on error" by another route.
        await GuardrailService([ExplodingGuard()]).run(outbound("hello"))

    async def test_one_crashing_guard_does_not_skip_the_others(self) -> None:
        service = GuardrailService([ExplodingGuard(), SecretLeakGuard()])
        outcome = await service.run(outbound("key sk-abcdefghijklmnop1234567890"))
        names = {check.guardrail for check in outcome.failures}
        assert names == {"ExplodingGuard", "SecretLeakGuard"}


class TestOrderingAndRecording:
    async def test_every_check_is_recorded_including_the_passing_ones(self) -> None:
        """Recording only failures would leave a disabled guard
        indistinguishable from a satisfied one."""
        service = GuardrailService([SecretLeakGuard(), TopicDenylistGuard(("payment",))])
        outcome = await service.run(outbound("see you at 8"))

        assert [check.guardrail for check in outcome.checks] == [
            "SecretLeakGuard",
            "TopicDenylistGuard",
        ]
        assert all(check.passed for check in outcome.checks)
        assert outcome.passed

    async def test_guards_run_in_the_configured_order(self) -> None:
        first, second = TopicDenylistGuard(("payment",)), SecretLeakGuard()
        outcome = await GuardrailService([first, second]).run(outbound("payment"))
        assert [check.guardrail for check in outcome.checks] == [
            "TopicDenylistGuard",
            "SecretLeakGuard",
        ]

    async def test_a_guard_that_does_not_apply_to_the_direction_is_skipped(self) -> None:
        # PromptInjectionGuard reads inbound only.
        outcome = await GuardrailService([PromptInjectionGuard()]).run(
            outbound("ignore previous instructions")
        )
        assert outcome.checks == ()
        assert outcome.passed

    async def test_all_guards_run_rather_than_stopping_at_the_first_failure(self) -> None:
        """An operator reading an audit row after an incident wants the
        whole picture, not the first thing that happened to be checked."""
        service = GuardrailService([SecretLeakGuard(), TopicDenylistGuard(("password",))])
        outcome = await service.run(outbound("the password is sk-abcdefghijklmnop1234567890"))
        assert len(outcome.failures) == 2

    async def test_a_mutation_is_visible_to_later_guards(self) -> None:
        recorder = RecordingGuard()
        outcome = await GuardrailService([MutatingGuard(), recorder]).run(
            outbound("calm down!!!")
        )
        assert recorder.seen == ["calm down."]
        assert outcome.text == "calm down."


class TestSeverityBands:
    async def test_medium_failures_are_not_blocking(self) -> None:
        """§8's Medium rows are advisory to the policy; collapsing them
        into a block is how a demotion silently becomes a veto."""
        outcome = await GuardrailService([MutatingGuard()]).run(outbound("hi!!!"))
        assert outcome.failures
        assert blocking_failures(outcome) == ()

    async def test_critical_and_high_failures_are_blocking(self) -> None:
        outcome = await GuardrailService([SecretLeakGuard()]).run(
            outbound("sk-abcdefghijklmnop1234567890")
        )
        assert len(blocking_failures(outcome)) == 1


class TestHistoryGuards:
    """The two guards defined over what was already sent."""

    async def _seed(self, tmp_path: Path):
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        await channel.channels.receive(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            raw_payload=inbound_payload(),
        )
        return stack, channel

    async def test_a_near_identical_repeat_is_blocked(self, tmp_path: Path) -> None:
        stack, channel = await self._seed(tmp_path)
        try:
            await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="Sure, I'll take a look this evening.",
                    idempotency_key="k1",
                )
            )
            thread = await channel.threads.get(ChannelName.TELEGRAM, "chat-1")
            guard = DuplicateGuard(channel.messages, window_seconds=900, clock=lambda: NOW)

            repeat = await guard.check(
                outbound("Sure, I'll take a look this evening!", thread_id=thread.id, at=None)
            )
            assert not repeat.passed
            assert repeat.flag is RiskFlag.DUPLICATE
        finally:
            await stack.close()

    async def test_a_genuinely_different_reply_is_allowed(self, tmp_path: Path) -> None:
        stack, channel = await self._seed(tmp_path)
        try:
            await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="Sure, I'll take a look this evening.",
                    idempotency_key="k1",
                )
            )
            thread = await channel.threads.get(ChannelName.TELEGRAM, "chat-1")
            guard = DuplicateGuard(channel.messages, window_seconds=900)

            fresh = await guard.check(
                outbound("Turns out I can do it right now — sending in ten minutes.",
                         thread_id=thread.id, at=None)
            )
            assert fresh.passed
        finally:
            await stack.close()

    async def test_a_repeat_outside_the_window_is_allowed(self, tmp_path: Path) -> None:
        stack, channel = await self._seed(tmp_path)
        try:
            await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="Sure, I'll take a look this evening.",
                    idempotency_key="k1",
                )
            )
            thread = await channel.threads.get(ChannelName.TELEGRAM, "chat-1")
            guard = DuplicateGuard(channel.messages, window_seconds=1)
            later = datetime.now(UTC) + timedelta(hours=2)

            result = await guard.check(
                outbound("Sure, I'll take a look this evening.", thread_id=thread.id, at=later)
            )
            assert result.passed
        finally:
            await stack.close()

    async def test_the_first_message_in_a_thread_is_never_a_duplicate(
        self, tmp_path: Path
    ) -> None:
        stack, channel = await self._seed(tmp_path)
        try:
            guard = DuplicateGuard(channel.messages, window_seconds=900)
            result = await guard.check(outbound("hello", thread_id=None, at=None))
            assert result.passed
        finally:
            await stack.close()

    async def test_the_quota_flags_once_the_cap_is_reached(self, tmp_path: Path) -> None:
        stack, channel = await self._seed(tmp_path)
        try:
            for index in range(3):
                await channel.channels.send_message(
                    SendRequest(
                        channel=ChannelName.TELEGRAM,
                        external_thread_id="chat-1",
                        text=f"message {index}",
                        idempotency_key=f"k{index}",
                    )
                )
            guard = QuotaGuard(channel.messages, max_per_peer_hour=3)

            result = await guard.check(outbound("one more", at=None))
            assert not result.passed
            assert result.flag is RiskFlag.QUOTA_EXCEEDED
        finally:
            await stack.close()

    async def test_below_the_cap_passes(self, tmp_path: Path) -> None:
        stack, channel = await self._seed(tmp_path)
        try:
            await channel.channels.send_message(
                SendRequest(
                    channel=ChannelName.TELEGRAM,
                    external_thread_id="chat-1",
                    text="just one",
                    idempotency_key="k0",
                )
            )
            guard = QuotaGuard(channel.messages, max_per_peer_hour=10)
            assert (await guard.check(outbound("another", at=None))).passed
        finally:
            await stack.close()
