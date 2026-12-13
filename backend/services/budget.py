"""In-memory, per-provider budget circuit breaker for LLM API spend.

Task 3 of the Phase 2A2 brief: a second provider (Anthropic Claude) has
a different price point than Gemini — a single flat token counter
(2A's original design) makes "N tokens" an unfair, meaningless shared
unit across providers. This module is the ONE place these limits are
defined; change them here, nowhere else. The Config Manager is
deferred — this file is a constants table and a guard class, not a
workaround for it.

Deliberately still token-based, not cost-based: hardcoding a
per-million-token price table would go stale the moment either
provider changes pricing, and a stale price is worse than no price —
it would silently under- or over-report real spend with a false sense
of precision. If cost-based accounting is ever genuinely needed, that
is a real feature (live pricing lookup, currency, etc.) for a later
phase, not something to fake here.

No persistence: counts reset on process restart, consistent with this
project having no persistence layer anywhere yet (conversation memory
has the same property — see backend/memory/conversation.py).
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from backend.core.interfaces import LLMUsage

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_output_tokens_per_request: int
    max_requests_per_minute: int
    max_tokens_per_day: int


# ---------------------------------------------------------------------------
# THE limits, per provider. Change them here — nowhere else. Conservative
# on purpose: these are paid APIs and it is cheaper to raise a limit later
# than to discover a runaway bill. Claude's limits are intentionally
# tighter than Gemini's — the Anthropic API is billed per token, not a
# subscription, and is significantly more expensive per token than
# Gemini; that price asymmetry is the entire reason the approval flow
# (backend/services/router.py, backend/api/routes.py) exists.
# ---------------------------------------------------------------------------
PROVIDER_LIMITS: dict[str, BudgetLimits] = {
    "gemini": BudgetLimits(
        max_output_tokens_per_request=2048,
        max_requests_per_minute=10,
        max_tokens_per_day=100_000,
    ),
    "claude": BudgetLimits(
        max_output_tokens_per_request=1024,
        max_requests_per_minute=5,
        max_tokens_per_day=20_000,
    ),
}
# ---------------------------------------------------------------------------


class BudgetExceededError(Exception):
    """Raised when a request would exceed one of a provider's limits.

    A clean, typed, user-facing error (ERROR_HANDLING.md §20: "clear
    language, actionable guidance") — never a silent hang, never an
    unbounded retry loop, and — critically for Claude — never a silent
    downgrade to a different provider. This is only ever raised for the
    provider actually selected for this request; nothing catches it to
    reroute elsewhere.
    """

    def __init__(self, provider: str, reason: str) -> None:
        self.provider = provider
        self.reason = reason
        super().__init__(f"[{provider}] {reason}")


class BudgetGuard:
    """Tracks and enforces one provider's limits.

    One instance per provider (constructed in ``backend/bootstrap.py``
    and passed into the routes that need it, keyed by provider name) —
    limits are per-provider and process-wide, not per-session, so there
    is exactly one guard per provider, not one per conversation.
    """

    def __init__(self, provider: str) -> None:
        if provider not in PROVIDER_LIMITS:
            raise ValueError(
                f"No budget limits configured for provider {provider!r}. "
                f"Add an entry to PROVIDER_LIMITS in {__name__}."
            )
        self._provider = provider
        self._limits = PROVIDER_LIMITS[provider]
        self._request_timestamps: deque[float] = deque()
        self._daily_tokens_used = 0
        self._daily_reset_at = _next_utc_midnight()

    def check_request_allowed(self) -> None:
        """Call before making an LLM call.

        Raises ``BudgetExceededError`` if this provider's rolling-minute
        request rate or daily token ceiling is already exhausted. Also
        records this request's timestamp against the rate limit — a
        request that gets this far counts, regardless of whether the
        call that follows succeeds.
        """
        self._maybe_reset_daily_counter()
        now = time.monotonic()
        self._evict_requests_older_than(now, window_seconds=60.0)

        if len(self._request_timestamps) >= self._limits.max_requests_per_minute:
            reason = (
                f"Rate limit: more than {self._limits.max_requests_per_minute} "
                "requests in the last minute. Wait a moment and try again."
            )
            self._log_trip(reason)
            raise BudgetExceededError(self._provider, reason)
        if self._daily_tokens_used >= self._limits.max_tokens_per_day:
            reason = (
                f"Daily token budget of {self._limits.max_tokens_per_day} tokens "
                "has been used up. Resets at UTC midnight."
            )
            self._log_trip(reason)
            raise BudgetExceededError(self._provider, reason)

        self._request_timestamps.append(now)

    def record_usage(self, usage: LLMUsage) -> None:
        """Count a completed call's tokens against the daily ceiling and
        log them (input/output separately, with the provider name and
        the current correlation ID) so real spend is observable from
        the logs rather than discovered on a bill.
        """
        self._maybe_reset_daily_counter()
        self._daily_tokens_used += usage.input_tokens + usage.output_tokens
        logger.info(
            "llm token usage",
            extra={
                "event": "LLMTokenUsage",
                "provider": self._provider,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "daily_tokens_used": self._daily_tokens_used,
            },
        )

    def _log_trip(self, reason: str) -> None:
        """Log a breaker trip explicitly (2A bug ② fix, extended with the
        provider name) — a request rejected here, before any provider
        call, would otherwise leave only the bare uvicorn access log
        line with no structured/correlation-ID'd record of *why*.
        """
        logger.warning(
            "budget limit exceeded",
            extra={"event": "BudgetExceeded", "provider": self._provider, "reason": reason},
        )

    def _evict_requests_older_than(self, now: float, *, window_seconds: float) -> None:
        while self._request_timestamps and now - self._request_timestamps[0] > window_seconds:
            self._request_timestamps.popleft()

    def _maybe_reset_daily_counter(self) -> None:
        if datetime.now(UTC).timestamp() >= self._daily_reset_at:
            self._daily_tokens_used = 0
            self._daily_reset_at = _next_utc_midnight()


def _next_utc_midnight() -> float:
    now = datetime.now(UTC)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp()
