"""One retry, when the provider itself said how long to wait.

Hermetic: no provider, no sleeping for real. The point of these is the
POLICY — when it retries, when it refuses to, and that it never invents a
delay — because the failure mode being prevented is a voice assistant
standing silent in a room for reasons nobody can see.
"""

from __future__ import annotations

import pytest

from backend.core.llm_exceptions import LLMRateLimitError, LLMTimeoutError
from backend.core.llm_retry import (
    _MAX_WAIT_S,
    parse_retry_after,
    with_rate_limit_retry,
)


class TestReadingTheAdvisedDelay:
    """Providers state it in prose; none of these SDKs give us a field."""

    def test_the_real_gemini_wording(self) -> None:
        # Copied from the live 429 that prompted this whole change.
        message = (
            "You exceeded your current quota, please check your plan and billing "
            "details. * Quota exceeded for metric: generativelanguage.googleapis.com/"
            "generate_content_free_tier_requests, limit: 20, model: gemini-2.5-flash "
            "Please retry in 13.078256501s."
        )
        assert parse_retry_after(message) == pytest.approx(13.078256501)

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Please retry in 5s.", 5.0),
            ("retry after 2 seconds", 2.0),
            ("Retry again in 0.5 sec", 0.5),
            ("RETRY IN 30S", 30.0),
        ],
    )
    def test_the_phrasings_the_providers_actually_use(
        self, message: str, expected: float
    ) -> None:
        assert parse_retry_after(message) == pytest.approx(expected)

    @pytest.mark.parametrize(
        "message",
        [
            "You exceeded your current quota.",
            "",
            "rate limited",
            # A delay in minutes is not seconds, and reading it as seconds
            # would wait 1/60th of what was asked and fail again.
            "Please retry in 5 minutes",
        ],
    )
    def test_a_message_that_did_not_say_reads_as_none(self, message: str) -> None:
        assert parse_retry_after(message) is None


class TestWhenItRetries:
    async def test_a_burst_limit_recovers_without_the_caller_noticing(self) -> None:
        calls = 0

        async def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise LLMRateLimitError("Please retry in 0s.", retry_after=0.0)
            return "the answer"

        assert await with_rate_limit_retry(flaky, provider="gemini") == "the answer"
        assert calls == 2

    async def test_a_successful_call_is_made_exactly_once(self) -> None:
        calls = 0

        async def fine() -> str:
            nonlocal calls
            calls += 1
            return "ok"

        assert await with_rate_limit_retry(fine, provider="gemini") == "ok"
        assert calls == 1

    async def test_other_errors_are_not_retried(self) -> None:
        """Only a rate limit is known to be transient. Retrying a timeout
        doubles the wait the owner already gave up on."""
        calls = 0

        async def slow() -> str:
            nonlocal calls
            calls += 1
            raise LLMTimeoutError("too slow")

        with pytest.raises(LLMTimeoutError):
            await with_rate_limit_retry(slow, provider="gemini")
        assert calls == 1


class TestWhenItRefusesTo:
    async def test_no_advised_delay_means_no_retry(self) -> None:
        """Guessing a delay is how a rate limit turns into a hang. An error
        the owner can see beats a silence they cannot explain."""
        calls = 0

        async def limited() -> str:
            nonlocal calls
            calls += 1
            raise LLMRateLimitError("quota exceeded", retry_after=None)

        with pytest.raises(LLMRateLimitError):
            await with_rate_limit_retry(limited, provider="gemini")
        assert calls == 1

    async def test_a_long_wait_is_reported_rather_than_stood_through(self) -> None:
        """This is a room with a person in it. A minute of silence and no
        explanation reads as broken, and they would rather be told."""
        calls = 0

        async def limited() -> str:
            nonlocal calls
            calls += 1
            raise LLMRateLimitError("retry in 300s", retry_after=300.0)

        with pytest.raises(LLMRateLimitError):
            await with_rate_limit_retry(limited, provider="gemini")
        assert calls == 1
        assert _MAX_WAIT_S < 300.0

    async def test_it_gives_up_after_one_retry(self) -> None:
        """A second 429 after waiting exactly as instructed is an exhausted
        quota, not a burst."""
        calls = 0

        async def always_limited() -> str:
            nonlocal calls
            calls += 1
            raise LLMRateLimitError("Please retry in 0s.", retry_after=0.0)

        with pytest.raises(LLMRateLimitError):
            await with_rate_limit_retry(always_limited, provider="gemini")
        assert calls == 2

    async def test_the_second_failure_surfaces_as_itself(self) -> None:
        """Not chained to the first as "during handling of the above",
        which buries the error that actually reached the owner."""

        async def limited() -> str:
            raise LLMRateLimitError("second failure", retry_after=0.0)

        with pytest.raises(LLMRateLimitError, match="second failure") as caught:
            await with_rate_limit_retry(limited, provider="gemini")
        assert caught.value.__context__ is None
