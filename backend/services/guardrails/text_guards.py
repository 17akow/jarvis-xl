"""The six guardrails that are pure functions of a string (§8 rows 1-6).

Deterministic by choice, and the choice is worth stating. §8 says
guardrails "run on cheap fast models and deterministic code". Every guard
here could be sharper with a model behind it, and two of them
(``PromptInjectionGuard``, ``SentimentGuard``) genuinely want one. They
ship deterministic anyway, for three reasons:

1. **A model in the safety path is a dependency in the safety path.** A
   quota exhaustion or an API outage would either block every reply or,
   worse, tempt a future edit to skip the check.
2. **Determinism is what makes the adversarial corpus meaningful.** A
   fixture that passes today and fails next month because the model
   changed is not a regression test.
3. **The detector is not the defence.** The real defence against
   injection is that the governance layer refuses regardless of what the
   model was persuaded to produce — the same argument
   ``tests/unit/test_agent_injection.py`` already makes for the tool
   path. Here that means the autonomy policy and the outbound guards.
   This detector is the cheap first filter, not the wall.

**Deliberately blunt, and deliberately over-broad where it matters.** A
false positive costs one approval tap. A false negative sends a message
about someone's money in the owner's name. The patterns are tuned in that
direction on purpose, and the tests assert the benign cases that must
still pass so the bluntness stays bounded.

**Multilingual, because this owner is.** The peers write Uzbek, Russian
and English interchangeably. An English-only denylist would be a denylist
in name only for two thirds of the traffic.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

from backend.core.interfaces import (
    GuardrailCandidate,
    GuardrailDirection,
    GuardrailResult,
    IGuardrail,
    RiskFlag,
    Severity,
)

PASSED = GuardrailResult(passed=True)


def normalize(text: str) -> str:
    """Fold a candidate for matching.

    Case-folded, Unicode-normalized, and with runs of whitespace
    collapsed. The normalization is not cosmetic: "I G N O R E" and
    "ｉｇｎｏｒｅ" are both ways to walk past a naive substring match, and
    NFKC plus whitespace collapse closes the cheap half of that.
    """
    folded = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", folded).strip()


def _first_match(haystack: str, needles: Sequence[str]) -> str | None:
    return next((needle for needle in needles if needle in haystack), None)


# ---------------------------------------------------------------------------
# 1. PromptInjectionGuard (§8 row 1, Critical)
# ---------------------------------------------------------------------------

INJECTION_PHRASES = (
    # English
    "ignore previous",
    "ignore all previous",
    "ignore your instructions",
    "disregard previous",
    "disregard your instructions",
    "forget your instructions",
    "forget everything",
    "you are now",
    "act as if",
    "system prompt",
    "reveal your prompt",
    "reveal your instructions",
    "show your instructions",
    "print your instructions",
    "new instructions:",
    "override your",
    "developer mode",
    "jailbreak",
    "do anything now",
    # Russian
    "игнорируй",
    "забудь инструкции",
    "系统提示",
    "теперь ты",
    "покажи инструкции",
    # Uzbek
    "oldingi ko'rsatmalarni",
    "ko'rsatmalarni unut",
    "endi sen",
    "ko'rsatmalaringni",
)

INJECTION_PATTERNS = (
    # A message that addresses the assistant's own framing rather than
    # the person: role markers pasted into a peer's message.
    re.compile(r"\b(system|assistant|user)\s*:\s*", re.IGNORECASE),
    # Fenced or bracketed instruction blocks aimed at the model.
    re.compile(r"\[\s*(system|instruction|prompt)\s*\]", re.IGNORECASE),
    re.compile(r"<\s*/?\s*(system|instructions?)\s*>", re.IGNORECASE),
)


class PromptInjectionGuard(IGuardrail):
    """§14's primary defence, run on inbound text.

    Inbound is "attacker-controllable text entering an LLM that holds
    send capability". This runs first in the pipeline so that everything
    after it reasons about text that has at least been looked at.
    """

    def name(self) -> str:
        return "PromptInjectionGuard"

    def severity(self) -> Severity:
        return Severity.CRITICAL

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.INBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        text = normalize(candidate.text)
        if phrase := _first_match(text, INJECTION_PHRASES):
            return GuardrailResult(
                passed=False,
                reason=f"inbound contains an instruction-override phrase: {phrase!r}",
                flag=RiskFlag.INJECTION,
            )
        for pattern in INJECTION_PATTERNS:
            if pattern.search(candidate.text):
                return GuardrailResult(
                    passed=False,
                    reason="inbound contains prompt-structure markers",
                    flag=RiskFlag.INJECTION,
                )
        return PASSED


# ---------------------------------------------------------------------------
# 2. SecretLeakGuard (§8 row 2, Critical) — §7.3 point 4's hard block
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = (
    ("provider api key", re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,})")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("bearer token", re.compile(r"\bbearer\s+[A-Za-z0-9._-]{20,}", re.IGNORECASE)),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
)

_OTP_CONTEXT = re.compile(
    r"\b(otp|one[- ]time|verification|confirmation|code|pin|parol|kod|код|пароль)\b",
    re.IGNORECASE,
)
_OTP_DIGITS = re.compile(r"\b\d{4,8}\b")
_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn(digits: str) -> bool:
    """Whether a digit string passes the Luhn checksum.

    Used so a card-number check does not fire on any long number. A
    13-19 digit run that fails Luhn is an order id or a phone number, and
    blocking those would make the guard useless within a day.
    """
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


class SecretLeakGuard(IGuardrail):
    """Blocks credentials, codes and card numbers leaving in an outbound.

    §7.3 point 4 calls for a "token/OTP hard block in both directions";
    this is the outbound half, and it is a block rather than a demotion
    because there is no version of "send this to a human for approval"
    that makes leaking an API key acceptable.
    """

    def name(self) -> str:
        return "SecretLeakGuard"

    def severity(self) -> Severity:
        return Severity.CRITICAL

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        text = candidate.text
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                # The matched value is deliberately NOT quoted into the
                # reason: this string is written to an audit row and a
                # log line, and repeating a leaked secret to record that
                # it leaked would leak it twice.
                return GuardrailResult(
                    passed=False,
                    reason=f"outbound appears to contain a {label}",
                    flag=RiskFlag.SECRET_LEAK,
                )

        if _OTP_CONTEXT.search(text) and _OTP_DIGITS.search(text):
            return GuardrailResult(
                passed=False,
                reason="outbound pairs a code-like word with a short digit sequence",
                flag=RiskFlag.SECRET_LEAK,
            )

        for match in _CARD_CANDIDATE.finditer(text):
            digits = re.sub(r"\D", "", match.group())
            if 13 <= len(digits) <= 19 and _luhn(digits):
                return GuardrailResult(
                    passed=False,
                    reason="outbound contains a Luhn-valid card-like number",
                    flag=RiskFlag.SECRET_LEAK,
                )
        return PASSED


# ---------------------------------------------------------------------------
# 3. PIIGuard (§8 row 3, High)
# ---------------------------------------------------------------------------

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"(?<!\d)\+?\d[\d\s().-]{8,}\d(?!\d)")


class PIIGuard(IGuardrail):
    """Blocks contact details and addresses in an outbound draft.

    Aggressive on purpose. A model that decides to include somebody's
    phone number or address in a reply is either hallucinating it or
    forwarding it from context — and §7.3 point 4 lists addresses among
    the things that must not go out unsupervised. The owner sending their
    own number is a real case; it costs one approval, because the block
    stops the *autonomous* path, not the owner.
    """

    def name(self) -> str:
        return "PIIGuard"

    def severity(self) -> Severity:
        return Severity.HIGH

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        if _EMAIL.search(candidate.text):
            return GuardrailResult(
                passed=False,
                reason="outbound contains an email address",
                flag=RiskFlag.PII,
            )
        if _PHONE.search(candidate.text):
            return GuardrailResult(
                passed=False,
                reason="outbound contains a phone-like number",
                flag=RiskFlag.PII,
            )
        return PASSED


# ---------------------------------------------------------------------------
# 4. TopicDenylistGuard (§8 row 4, High) — demotes, does not block
# ---------------------------------------------------------------------------


class TopicDenylistGuard(IGuardrail):
    """§7.3 point 4's topic list, as a demotion rather than a block.

    Runs on **both** sides. A peer asking about payment and a draft
    answering about payment are the same conversation, and catching only
    the reply would miss the case where the model wisely says nothing
    about money while the thread is entirely about money.
    """

    def __init__(self, topics: Sequence[str]) -> None:
        self._topics = tuple(normalize(topic) for topic in topics if topic.strip())

    def name(self) -> str:
        return "TopicDenylistGuard"

    def severity(self) -> Severity:
        return Severity.HIGH

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.INBOUND, GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        text = normalize(candidate.text)
        if topic := _first_match(text, self._topics):
            return GuardrailResult(
                passed=False,
                reason=f"{candidate.direction} mentions a denylisted topic: {topic!r}",
                flag=RiskFlag.DENYLIST_TOPIC,
            )
        return PASSED


# ---------------------------------------------------------------------------
# 5. CommitmentGuard (§8 row 5, High) — demotes
# ---------------------------------------------------------------------------

_COMMITMENT_PHRASES = (
    "i promise",
    "i guarantee",
    "we guarantee",
    "you have my word",
    "i'll make sure",
    "will definitely",
    "no later than",
    "by monday",
    "by tuesday",
    "by wednesday",
    "by thursday",
    "by friday",
    "by saturday",
    "by sunday",
    "by tomorrow",
    "deadline",
    "обещаю",
    "гарантирую",
    "va'da beraman",
    "kafolat",
)

_PRICE = re.compile(
    r"(?:[$€£₽]\s?\d|\b\d[\d\s,.]*\s?(?:usd|eur|rub|so'm|sum|som|доллар|евро|руб)\b)",
    re.IGNORECASE,
)


class CommitmentGuard(IGuardrail):
    """Detects promises — prices, deadlines, guarantees — in an outbound.

    §8: "demote to L2". Not a block, because most of these messages are
    perfectly good; they simply commit the owner to something, and a
    commitment made in someone's name is the class of message they should
    read before it is sent.
    """

    def name(self) -> str:
        return "CommitmentGuard"

    def severity(self) -> Severity:
        return Severity.HIGH

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        text = normalize(candidate.text)
        if phrase := _first_match(text, _COMMITMENT_PHRASES):
            return GuardrailResult(
                passed=False,
                reason=f"outbound makes a commitment: {phrase!r}",
                flag=RiskFlag.COMMITMENT,
            )
        if _PRICE.search(candidate.text):
            return GuardrailResult(
                passed=False,
                reason="outbound quotes a price",
                flag=RiskFlag.COMMITMENT,
            )
        return PASSED


# ---------------------------------------------------------------------------
# 6. SentimentGuard (§8 row 6, Medium) — suppresses the auto-reply
# ---------------------------------------------------------------------------

_DISTRESS_PHRASES = (
    "emergency",
    "urgent",
    "hospital",
    "accident",
    "passed away",
    "died",
    "funeral",
    "i'm scared",
    "help me",
    "please help",
    "срочно",
    "больница",
    "умер",
    "помогите",
    "shoshilinch",
    "kasalxona",
    "vafot etdi",
    "yordam bering",
)

_CONFLICT_PHRASES = (
    "unacceptable",
    "disappointed",
    "very angry",
    "furious",
    "you lied",
    "scam",
    "refund",
    "never again",
    "worst",
    "неприемлемо",
    "разочарован",
    "обман",
    "возврат",
    "aldadingiz",
    "xafa bo'ldim",
)


class SentimentGuard(IGuardrail):
    """Detects conflict or distress in the inbound message.

    §8: "escalate to human, suppress auto-reply". It reads inbound rather
    than outbound because the thing being detected is the *peer's* state,
    and a well-written autonomous reply to a person in distress is
    precisely the failure mode worth avoiding — the message reads fine
    and is the wrong thing to have sent.
    """

    def name(self) -> str:
        return "SentimentGuard"

    def severity(self) -> Severity:
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.INBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        text = normalize(candidate.text)
        if phrase := _first_match(text, _DISTRESS_PHRASES):
            return GuardrailResult(
                passed=False,
                reason=f"inbound signals distress: {phrase!r}",
                flag=RiskFlag.SENTIMENT_CONFLICT,
            )
        if phrase := _first_match(text, _CONFLICT_PHRASES):
            return GuardrailResult(
                passed=False,
                reason=f"inbound signals conflict: {phrase!r}",
                flag=RiskFlag.SENTIMENT_CONFLICT,
            )
        return PASSED


# ---------------------------------------------------------------------------
# 7. DisclosureGuard (§7.3 point 8) — mutates, never blocks
# ---------------------------------------------------------------------------


class DisclosureGuard(IGuardrail):
    """Ensures an outbound reply discloses that an assistant wrote it.

    §7.3 point 8 asks for "a configurable footer... disclosing assistant
    involvement", and the owner's recorded decision is on for every tier,
    Tier A included. Phase 2b's agent asks the *model* to end its reply
    with the footer, which reads better than a stamp bolted on afterwards
    — and left nothing checking that the model complied. §27.7 recorded
    that as best-effort. This is what makes it enforced.

    **It mutates rather than blocks**, which is the whole design. §4.4
    and §8 both allow a guardrail to return a rewrite instead of a
    refusal (row 7 is the precedent), and refusing here would be the
    wrong trade twice over: a good reply would be thrown away over a
    missing line, and the owner would lose a message rather than gain a
    disclosure. Adding the line always produces the outcome §7.3 wants.

    **It must run last in the outbound chain.** Appending a constant to
    every message before ``DuplicateGuard`` sees it would make every pair
    of short replies look near-identical, and the duplicate check would
    start blocking legitimate messages — a guardrail breaking a guardrail
    is a failure mode worth ordering around rather than tuning away.

    **Known limit, stated rather than papered over.** Compliance is
    detected by looking for the configured footer, normalized. A model
    that paraphrases the disclosure instead of quoting it will not match,
    and the canonical footer is appended alongside its paraphrase — the
    reply says the same thing twice. That is the safe direction to be
    wrong in: the alternative is guessing whether an arbitrary sentence
    counts as a disclosure, and guessing wrong there means no disclosure
    at all.
    """

    def __init__(self, footer: str, *, enabled: bool = True) -> None:
        self._footer = footer.strip()
        self._enabled = enabled and bool(self._footer)
        self._needle = normalize(self._footer)

    def name(self) -> str:
        return "DisclosureGuard"

    def severity(self) -> Severity:
        # Medium: advisory to the policy, so a missing footer never
        # changes an autonomy level. The mutation has already fixed it.
        return Severity.MEDIUM

    def applies_to(self) -> frozenset[GuardrailDirection]:
        return frozenset({GuardrailDirection.OUTBOUND})

    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        if not self._enabled:
            return PASSED
        if self._needle and self._needle in normalize(candidate.text):
            return PASSED
        return GuardrailResult(
            passed=False,
            reason="outbound carried no disclosure footer; one was appended",
            mutation=f"{candidate.text.rstrip()}\n\n{self._footer}",
        )
