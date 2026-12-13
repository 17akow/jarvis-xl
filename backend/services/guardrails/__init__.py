"""Guardrail pipeline (COWORK_ZONE.md §4.4, §8).

Eight of §8's ten guardrails, plus one §8 does not list.
``BrandVoiceGuard`` (row 7) and ``PlatformPolicyGuard`` (row 10) are
absent: both compare a candidate against Instagram artefacts — past post
performance, hashtag and aspect-ratio rules — and have no meaning for a
direct message. They arrive with the phase that has something for them
to check.

``DisclosureGuard`` is the addition. §8's table has no row for it, but
§7.3 point 8 requires the disclosure and nothing was enforcing it — the
model was asked to include the footer and never checked. It mutates
rather than blocks, following row 7's precedent, and runs last so its
constant footer cannot make every short reply look like a duplicate.

See ``service.py`` for the ordered, fail-closed runner, ``text_guards.py``
for the six that are pure functions of a string, and
``history_guards.py`` for the two defined over what was already sent.
"""

from backend.services.guardrails.history_guards import DuplicateGuard, QuotaGuard
from backend.services.guardrails.service import (
    GuardrailCheck,
    GuardrailOutcome,
    GuardrailService,
    blocking_failures,
)
from backend.services.guardrails.text_guards import (
    CommitmentGuard,
    DisclosureGuard,
    PIIGuard,
    PromptInjectionGuard,
    SecretLeakGuard,
    SentimentGuard,
    TopicDenylistGuard,
)

__all__ = [
    "CommitmentGuard",
    "DisclosureGuard",
    "DuplicateGuard",
    "GuardrailCheck",
    "GuardrailOutcome",
    "GuardrailService",
    "PIIGuard",
    "PromptInjectionGuard",
    "QuotaGuard",
    "SecretLeakGuard",
    "SentimentGuard",
    "TopicDenylistGuard",
    "blocking_failures",
]
