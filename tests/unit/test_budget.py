"""Unit tests for backend.services.budget.BudgetGuard — each limit
tripping per provider, independence between providers, and that a
request within all limits is recorded correctly.
"""

from __future__ import annotations

import json
import logging

import pytest

from backend.core.interfaces import LLMUsage
from backend.core.logging import _JsonFormatter, reset_correlation_id, set_correlation_id
from backend.services.budget import PROVIDER_LIMITS, BudgetExceededError, BudgetGuard

_GEMINI_LIMITS = PROVIDER_LIMITS["gemini"]
_CLAUDE_LIMITS = PROVIDER_LIMITS["claude"]


class TestConstruction:
    def test_unknown_provider_raises(self) -> None:
        with pytest.raises(ValueError, match="No budget limits configured"):
            BudgetGuard("not-a-real-provider")


class TestRequestRateLimit:
    def test_allows_up_to_the_limit(self) -> None:
        guard = BudgetGuard("gemini")
        for _ in range(_GEMINI_LIMITS.max_requests_per_minute):
            guard.check_request_allowed()  # must not raise

    def test_trips_after_the_limit(self) -> None:
        guard = BudgetGuard("gemini")
        for _ in range(_GEMINI_LIMITS.max_requests_per_minute):
            guard.check_request_allowed()

        with pytest.raises(BudgetExceededError) as exc_info:
            guard.check_request_allowed()

        assert "Rate limit" in str(exc_info.value)
        assert exc_info.value.provider == "gemini"

    def test_trip_is_logged_with_provider_name(self, caplog: pytest.LogCaptureFixture) -> None:
        """A rejected request must leave a structured log line, not just
        the exception itself -- otherwise a request that never reaches
        the provider (and so never gets the provider call's own log
        line) leaves no record of why it failed.
        """
        guard = BudgetGuard("claude")
        for _ in range(_CLAUDE_LIMITS.max_requests_per_minute):
            guard.check_request_allowed()

        with (
            caplog.at_level(logging.WARNING, logger="backend.services.budget"),
            pytest.raises(BudgetExceededError),
        ):
            guard.check_request_allowed()

        assert len(caplog.records) == 1
        assert caplog.records[0].event == "BudgetExceeded"  # type: ignore[attr-defined]
        assert caplog.records[0].provider == "claude"  # type: ignore[attr-defined]

    def test_rolling_window_frees_up_after_eviction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A request older than the 60s window no longer counts against
        the limit — simulated by advancing the monotonic clock the
        guard reads, rather than a real 60s sleep.
        """
        guard = BudgetGuard("gemini")
        current_time = 1_000.0
        monkeypatch.setattr("backend.services.budget.time.monotonic", lambda: current_time)

        for _ in range(_GEMINI_LIMITS.max_requests_per_minute):
            guard.check_request_allowed()

        current_time += 61.0  # past the 60s rolling window
        guard.check_request_allowed()  # must not raise

    def test_providers_trip_independently(self) -> None:
        """Exhausting Claude's (tighter) rate limit must not affect
        Gemini's guard at all -- each provider's spend is isolated.
        """
        gemini_guard = BudgetGuard("gemini")
        claude_guard = BudgetGuard("claude")

        for _ in range(_CLAUDE_LIMITS.max_requests_per_minute):
            claude_guard.check_request_allowed()
        with pytest.raises(BudgetExceededError):
            claude_guard.check_request_allowed()

        gemini_guard.check_request_allowed()  # must not raise


class TestDailyTokenCeiling:
    def test_trips_once_daily_usage_reaches_the_ceiling(self) -> None:
        guard = BudgetGuard("claude")
        guard.record_usage(
            LLMUsage(input_tokens=_CLAUDE_LIMITS.max_tokens_per_day, output_tokens=0)
        )

        with pytest.raises(BudgetExceededError) as exc_info:
            guard.check_request_allowed()

        assert "Daily token budget" in str(exc_info.value)

    def test_allows_requests_below_the_ceiling(self) -> None:
        guard = BudgetGuard("gemini")
        guard.record_usage(LLMUsage(input_tokens=10, output_tokens=10))

        guard.check_request_allowed()  # must not raise

    def test_resets_at_the_next_utc_midnight(self, monkeypatch: pytest.MonkeyPatch) -> None:
        guard = BudgetGuard("gemini")
        guard.record_usage(
            LLMUsage(input_tokens=_GEMINI_LIMITS.max_tokens_per_day, output_tokens=0)
        )

        # Force the guard to believe the reset time has passed.
        monkeypatch.setattr(guard, "_daily_reset_at", 0.0)

        guard.check_request_allowed()  # must not raise — counter reset


class TestUsageLogging:
    def test_records_usage_logs_input_output_provider_and_correlation_id(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = set_correlation_id("test-corr-budget")
        try:
            guard = BudgetGuard("claude")
            with caplog.at_level(logging.INFO, logger="backend.services.budget"):
                guard.record_usage(LLMUsage(input_tokens=7, output_tokens=13))
            assert len(caplog.records) == 1
            # Format while the correlation ID is still set — the
            # formatter reads it at format() time via the ContextVar,
            # not from the record itself.
            formatted = json.loads(_JsonFormatter().format(caplog.records[0]))
        finally:
            reset_correlation_id(token)

        assert formatted["input_tokens"] == 7
        assert formatted["output_tokens"] == 13
        assert formatted["provider"] == "claude"
        assert formatted["event"] == "LLMTokenUsage"
        assert formatted["correlation_id"] == "test-corr-budget"
