"""Provider Router — classifies a message and suggests Gemini or Claude,
with a human-readable reason (docs/MODEL_PROVIDER.md §7 "Provider
Router" / §9 "Model Selection": "Coding | Gemini / Claude").

Lives in ``backend/services/`` alongside ``backend/services/budget.py``:
``services/__init__.py``'s own docstring scopes this package as
"cross-cutting coordination logic that does not belong to a single
Manager" — classifying a message to suggest a provider is exactly
that, and there is no Manager layer yet for it to belong to instead.

Deliberately dumb: keyword/heuristic matching, not an LLM call (that
would be a paid call just to decide whether to make another paid call)
and not a trained classifier. It WILL misfire sometimes — that is
exactly why the user is asked rather than switched silently (the
approval flow in ``backend/api/routes.py``).

The router only classifies; it never calls a provider — mirrors
MODEL_PROVIDER.md §19 ("Agents never call providers directly"); the
same separation applies one layer up here: this module decides,
``backend/api/chat_service.py`` dispatches.
"""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_PROVIDER = "gemini"
SUGGESTED_PROVIDER = "claude"

# One obvious, easy-to-tune place for the keyword list (mirrors
# backend/services/budget.py's constants-at-the-top pattern). Simple
# substring matching, English and Uzbek mixed to match this project's
# bilingual usage (see the "salom" examples throughout this project's
# own briefs) — not word-boundary-aware on purpose, keeping the rule
# set trivially easy to read and tune rather than "correct" in a
# linguistic sense. Gemini is already documented as coding-capable
# (MODEL_PROVIDER.md §8), so a misfire here costs an extra question,
# never a wrong answer.
_CODING_KEYWORDS = (
    "code",
    "bug",
    "function",
    "error",
    "refactor",
    "debug",
    "exception",
    "stack trace",
    "traceback",
    "compile",
    "syntax",
    "variable",
    "algorithm",
    "regex",
    "script",
    "kod",
    "xato",
    "funksiya",
)


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    """``provider``: the provider to use directly if ``reason`` is
    ``None`` (the default path, no question asked), or the *suggested*
    provider awaiting approval if ``reason`` is set.

    ``reason``: a short, human-readable explanation shown to the user,
    not just logged — Task 4's explicit instruction: "the user sees the
    reason, not just the suggestion. An unexplained 'switch to Claude?'
    prompt is a prompt people click through without reading."
    """

    provider: str
    reason: str | None


def classify(message: str) -> RoutingDecision:
    """Classify a chat message and suggest a provider."""
    lowered = message.lower()
    matched = [keyword for keyword in _CODING_KEYWORDS if keyword in lowered]
    if matched:
        shown = ", ".join(repr(keyword) for keyword in matched[:3])
        return RoutingDecision(provider=SUGGESTED_PROVIDER, reason=f"mentions {shown}")
    return RoutingDecision(provider=DEFAULT_PROVIDER, reason=None)
