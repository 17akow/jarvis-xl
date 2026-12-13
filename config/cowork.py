"""Cowork Zone configuration (COWORK_ZONE.md §16).

**Placement, and a deviation stated rather than assumed.** Every other
file in this directory is a placeholder declaring that ``/config`` holds
data only — "no logic, no classes, no I/O" — with loading and validation
belonging to ``backend/config/``, the Configuration Manager. That
manager does not exist yet: ``backend/config/`` is a docstring. §16
nevertheless requires this configuration to be "validated at startup".

So this module holds the typed shape, the defaults, and a **pure**
``validate()``. The "no I/O" half of the convention holds exactly — this
file opens nothing, reads no environment, and imports nothing from
``backend/`` — while the validation §16 asks for exists somewhere real
instead of waiting on an unbuilt manager. When the Configuration Manager
lands it takes over loading and precedence; these dataclasses become the
schema it loads into, and ``validate()`` moves behind its
``IConfiguration.validate()``.

**No secrets** (§16, PROJECT_RULES §14, SECURITY.md §6). Nothing here is
a credential and nothing here may become one. Adapter tokens, the
Telegram bot token and the Graph API token resolve through the secret
store at the point of use — which is why the ``channels`` section below
carries adapter *names* and rate limits, never keys.

**Scope.** Only ``zones``, ``watermarks`` and ``quotas`` are load-bearing
in Phase 0. §16's ``autonomy``, ``channels``, ``content``, ``guardrails``
and ``workflows`` sections are defined with validated defaults so the
shape is fixed and a later phase adds behaviour rather than schema — but
nothing reads them yet, and they are deliberately inert. Quotas are
likewise validated and stored but unenforced: there is no LLM call and
no outbound message in this phase to meter.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CoworkConfigError(ValueError):
    """Raised when configuration fails validation at startup.

    Deliberately fatal rather than an ``ErrorResult``: a zone running on
    configuration nobody validated is worse than a process that refuses
    to start. Every message names the offending field.
    """

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        joined = "; ".join(self.problems)
        super().__init__(f"invalid cowork configuration: {joined}")


@dataclass(frozen=True, slots=True)
class ZoneQuotas:
    """Per-zone ceilings (§3.1, §7.3 item 5).

    Validated and persisted from this phase, enforced from the phase
    that introduces something to meter.
    """

    max_llm_spend_usd_per_day: float = 5.0
    max_outbound_per_hour: int = 60
    max_outbound_per_day: int = 500


@dataclass(frozen=True, slots=True)
class ZoneWatermarks:
    """Backpressure thresholds (§12).

    When the backlog exceeds ``queue_high``, the zone stops accepting
    non-critical scheduled work while continuing inbound replies —
    §12's "conversations degrade last". It resumes accepting once the
    backlog falls back to ``queue_resume``.

    Two thresholds rather than one because a single threshold flaps: a
    board hovering at the limit would flip between accepting and
    refusing on every task.
    """

    queue_high: int = 100
    queue_resume: int = 50


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
    """One channel's outbound allowance (§12, §16's ``rate_limits{}``).

    ``burst`` is how many sends may go out back-to-back after an idle
    period; ``per_second`` is the sustained refill. The defaults are
    conservative rather than maximal — Telegram's guidance is roughly one
    message per second to a single chat, and a bot that discovers the
    real ceiling by hitting it discovers it as a ban.
    """

    burst: int = 3
    per_second: float = 1.0


@dataclass(frozen=True, slots=True)
class TelegramChannelConfig:
    """§16's ``channels.telegram``.

    No token here, and none may ever be added: §16, PROJECT_RULES §14 and
    SECURITY.md §6 all keep secrets out of configuration. The bot token
    resolves through ``ICredentialResolver`` at the point of use.

    ``owner_chat_id`` is not a secret — it is an identifier, the same kind
    of thing as a username — so it belongs here. §14 makes it the basis of
    owner authentication for control commands; nothing reads it yet,
    because the command grammar is Phase 2.
    """

    enabled: bool = False
    """Off unless configured. A channel enabled by default would have the
    zone poll an API it has no credential for on every start."""

    adapter: str = "telegram_bot"
    """Names the adapter, and with it the credential it resolves.

    The two are the same string on purpose rather than two fields: an
    adapter and the secret it authenticates with are the same choice, and
    splitting them invites a configuration where the Telegram adapter
    resolves the Instagram key. Pointing this at a name the keychain does
    not hold is also how a staging or test run gets a channel that
    refuses cleanly instead of reaching the real vendor."""
    owner_chat_id: str | None = None
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    poll_timeout_seconds: int = 25


@dataclass(frozen=True, slots=True)
class ChannelsConfig:
    """§16's ``channels`` section, typed.

    §16 lists ``instagram`` alongside ``telegram``. It is absent here for
    the reason migration 5 left four tables out: the Instagram adapter
    arrives in §18's Phase 3, with a real account and real payloads, and
    a configuration section for an adapter that cannot be constructed is
    a setting nobody can set correctly.
    """

    telegram: TelegramChannelConfig = field(default_factory=TelegramChannelConfig)


# §7.1's autonomy levels and §7.2's peer tiers, as plain strings.
#
# **Why not import the enums.** This module's stated invariant is that it
# "imports nothing from ``backend/``" — that is what keeps /config data-only
# while the Configuration Manager does not exist. Importing AutonomyLevel and
# PeerTier here would break it for a typing convenience. So the vocabulary is
# duplicated as literals and converted at the boundary by the service that
# reads it, and ``tests/unit/cowork/test_config.py`` asserts these two tuples
# match the enums exactly — a divergence fails the build rather than shipping
# a configuration nobody can express.
AUTONOMY_LEVELS = ("L0", "L1", "L2", "L3")
PEER_TIERS = ("A", "B", "unknown", "group")


@dataclass(frozen=True, slots=True)
class SeededPeer:
    """One row seeded into ``peer_tiers`` at startup (§7.3 point 1).

    Config seeds; it does not grant. A peer seeded as tier A is
    *eligible* for L3 and still runs at L1 until shadow mode measures
    agreement (§7.3 point 7) — otherwise "promotion is earned" would be
    decorative and the tier would be exactly the hopeful config flag §7.3
    exists to replace.

    Seeding writes a row only where none exists. Measured state
    (``agreement_rate``, ``sample_size``, ``shadow_until``) is the
    evaluator's, and a restart must not reset it.
    """

    channel: str
    peer_id: str
    tier: str
    notes: str = ""


@dataclass(frozen=True, slots=True)
class AutonomyConfig:
    """§16's ``autonomy`` section, load-bearing from Phase 2a."""

    levels: Mapping[str, str] = field(
        default_factory=lambda: {
            # §7.2's Telegram rows, verbatim.
            "A": "L3",
            "B": "L2",
            "unknown": "L1",
            "group": "L0",
        }
    )
    """Tier -> level. §7.2 is a table per surface; Telegram is the only
    surface with an agent, so this is Telegram's row set. Instagram's
    rows arrive with the agent that would obey them."""

    recall_seconds: int = 90
    """§7.3 point 3's default. Telegram lets a bot delete its own message
    for 48 hours, so the vendor is not the binding constraint here — this
    is a judgement about how long the owner realistically has to notice a
    wrong message, not about what the API permits."""

    recall_notice: str = "(this message was withdrawn)"
    """What replaces a recalled message when the vendor refuses to delete
    it. Visible to the peer, so it says what happened rather than
    pretending nothing did."""

    shadow_days: int = 7
    promotion_threshold: float = 0.90
    promotion_min_exchanges: int = 20
    """§7.3 point 7: ">= 90% over >= 20 exchanges", after 7 days."""

    denylist_topics: tuple[str, ...] = (
        # §7.3 point 4's list, as matchable terms. Deliberately blunt and
        # deliberately over-broad: a false positive costs one approval
        # tap, a false negative sends a message about someone's money.
        "payment",
        "invoice",
        "card number",
        "bank",
        "transfer",
        "password",
        "otp",
        "verification code",
        "credential",
        "contract",
        "agreement",
        "legally",
        "diagnosis",
        "prescription",
        "medication",
    )

    disclosure_enabled: bool = True
    """§7.3 point 8. Owner's decision, recorded: on for every tier
    including A."""

    disclosure_footer: str = "\n\n— sent by J.A.R.V.I.S on Alex's behalf"

    peers: tuple[SeededPeer, ...] = ()

    system_prompt: str = (
        "You are drafting a short reply on the owner's behalf in a "
        "personal messaging thread. Match the language of the incoming "
        "message. Be brief, warm and specific. Never promise a price, a "
        "deadline or a commitment. Never share credentials, codes or "
        "payment details. If you are unsure what the owner would say, "
        "say less rather than guessing."
    )
    """One configurable prompt, and explicitly not voice-matching. Real
    persona work is out of scope for this phase; ``backend/core/persona.py``
    is a different voice for a different audience (the assistant talking
    to the owner) and is deliberately not reused here."""


@dataclass(frozen=True, slots=True)
class GuardrailsConfig:
    """§16's ``guardrails`` section."""

    enabled: tuple[str, ...] = (
        # §8's ordering is the pipeline's ordering: the injection gate
        # runs first because everything after it reasons about text an
        # attacker may have written.
        "PromptInjectionGuard",
        "SecretLeakGuard",
        "PIIGuard",
        "TopicDenylistGuard",
        "CommitmentGuard",
        "SentimentGuard",
        "DuplicateGuard",
        "QuotaGuard",
        # Last, deliberately. It appends a constant to every reply, and a
        # constant appended before DuplicateGuard runs would make every
        # pair of short messages look near-identical.
        "DisclosureGuard",
    )
    """BrandVoiceGuard and PlatformPolicyGuard (§8 rows 7 and 10) are
    absent: both compare against Instagram artefacts and have no meaning
    for a direct message. They arrive with Phase 4.

    DisclosureGuard is in §8's spirit but not its table: §7.3 point 8
    requires the disclosure, and until Phase 2b nothing verified the
    model had included it."""

    fail_mode: str = "closed"
    """§8: "If any guardrail errors, the verdict is block — never pass on
    error." Configurable only so the value is visible; ``open`` is
    rejected by validation, because a guardrail pipeline that can be
    configured off is not a guardrail pipeline."""

    duplicate_window_seconds: int = 900
    max_outbound_per_peer_hour: int = 10


@dataclass(frozen=True, slots=True)
class ZoneConfig:
    """One zone (§16's ``zones[]``)."""

    name: str
    enabled: bool = True
    timezone: str = "UTC"
    members: tuple[str, ...] = ()
    quotas: ZoneQuotas = field(default_factory=ZoneQuotas)
    watermarks: ZoneWatermarks = field(default_factory=ZoneWatermarks)

    # Timing. §16 does not list these; they belong to the zone rather
    # than to a global, because a zone whose work is slow needs a longer
    # lease than one answering DMs.
    lease_seconds: int = 120
    surface_lock_seconds: int = 120
    worker_concurrency: int = 4
    """Bound on concurrent task execution per worker (§12's "bounded
    asyncio.Semaphore")."""

    poll_interval_seconds: float = 1.0
    """How long a worker waits after finding an empty board. Short
    enough to feel immediate, long enough not to spin."""


@dataclass(frozen=True, slots=True)
class CoworkConfig:
    """The whole ``config/cowork.py`` document."""

    zones: tuple[ZoneConfig, ...]

    # --- §16 sections that are shape-only in this phase ---------------
    autonomy: AutonomyConfig = field(default_factory=AutonomyConfig)
    channels: ChannelsConfig = field(default_factory=ChannelsConfig)
    content: Mapping[str, Any] = field(default_factory=dict)
    guardrails: GuardrailsConfig = field(default_factory=GuardrailsConfig)
    workflows: Mapping[str, Any] = field(default_factory=dict)

    def zone(self, name: str) -> ZoneConfig | None:
        for zone in self.zones:
            if zone.name == name:
                return zone
        return None

    @property
    def enabled_zones(self) -> tuple[ZoneConfig, ...]:
        return tuple(zone for zone in self.zones if zone.enabled)

    def validate(self) -> tuple[str, ...]:
        """Return every problem found. Empty means valid.

        Returns all problems rather than raising on the first, so a
        misconfigured file is fixed in one pass instead of one restart
        per mistake.
        """
        problems: list[str] = []
        if not self.zones:
            problems.append("zones: at least one zone must be configured")

        seen: set[str] = set()
        for index, zone in enumerate(self.zones):
            where = f"zones[{index}]"
            if not zone.name or not zone.name.strip():
                problems.append(f"{where}.name: must be a non-empty name")
            elif zone.name in seen:
                # Zone names are the lookup key and are UNIQUE in the
                # schema; duplicates here would surface as an opaque
                # database error at startup instead of a clear message.
                problems.append(f"{where}.name: duplicate zone name {zone.name!r}")
            else:
                seen.add(zone.name)

            try:
                ZoneInfo(zone.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                problems.append(f"{where}.timezone: unknown timezone {zone.timezone!r}")

            if any(not member.strip() for member in zone.members):
                problems.append(f"{where}.members: member names must be non-empty")
            if len(set(zone.members)) != len(zone.members):
                problems.append(f"{where}.members: duplicate member")

            problems.extend(_validate_watermarks(zone.watermarks, where))
            problems.extend(_validate_quotas(zone.quotas, where))

            if zone.lease_seconds <= 0:
                problems.append(f"{where}.lease_seconds: must be positive")
            if zone.surface_lock_seconds <= 0:
                problems.append(f"{where}.surface_lock_seconds: must be positive")
            if zone.worker_concurrency < 1:
                problems.append(f"{where}.worker_concurrency: must be at least 1")
            if zone.poll_interval_seconds <= 0:
                problems.append(f"{where}.poll_interval_seconds: must be positive")

        problems.extend(_validate_channels(self.channels))
        problems.extend(_validate_autonomy(self.autonomy))
        problems.extend(_validate_guardrails(self.guardrails))
        return tuple(problems)


def _validate_autonomy(autonomy: AutonomyConfig) -> list[str]:
    """Reject an autonomy configuration that cannot mean what it says.

    The load-bearing check is the last one: a seeded tier that is not a
    known tier would silently resolve to the unknown-peer level, which
    looks like the whitelist working and is in fact the whitelist being
    ignored.
    """
    problems: list[str] = []
    where = "autonomy"
    for tier, level in autonomy.levels.items():
        if tier not in PEER_TIERS:
            problems.append(f"{where}.levels: unknown peer tier {tier!r}")
        if level not in AUTONOMY_LEVELS:
            problems.append(f"{where}.levels[{tier}]: unknown autonomy level {level!r}")
    for tier in PEER_TIERS:
        if tier not in autonomy.levels:
            # A missing row is not "fall back to something sensible" —
            # there is no sensible fallback for an autonomy level.
            problems.append(f"{where}.levels: no level configured for tier {tier!r}")

    if autonomy.recall_seconds < 0:
        problems.append(f"{where}.recall_seconds: must not be negative")
    if autonomy.shadow_days < 0:
        problems.append(f"{where}.shadow_days: must not be negative")
    if not 0.0 < autonomy.promotion_threshold <= 1.0:
        problems.append(f"{where}.promotion_threshold: must be within (0, 1]")
    if autonomy.promotion_min_exchanges < 1:
        problems.append(f"{where}.promotion_min_exchanges: must be at least 1")
    if autonomy.disclosure_enabled and not autonomy.disclosure_footer.strip():
        problems.append(f"{where}.disclosure_footer: must not be blank when disclosure is on")
    if not autonomy.system_prompt.strip():
        problems.append(f"{where}.system_prompt: must not be blank")

    seen: set[tuple[str, str]] = set()
    for index, peer in enumerate(autonomy.peers):
        at = f"{where}.peers[{index}]"
        if peer.tier not in PEER_TIERS:
            problems.append(f"{at}.tier: unknown peer tier {peer.tier!r}")
        if peer.tier == "group":
            # A tier that describes a thread shape cannot be assigned to
            # a person; permitting it would create a row that the policy
            # would then have to decide whether to believe.
            problems.append(f"{at}.tier: 'group' is a thread property, not a peer tier")
        if not peer.peer_id.strip():
            problems.append(f"{at}.peer_id: must not be blank")
        key = (peer.channel, peer.peer_id)
        if key in seen:
            problems.append(f"{at}: duplicate seed for {peer.channel}/{peer.peer_id}")
        seen.add(key)
    return problems


def _validate_guardrails(guardrails: GuardrailsConfig) -> list[str]:
    problems: list[str] = []
    where = "guardrails"
    if guardrails.fail_mode != "closed":
        # §8 is not ambiguous, and a pipeline that can be configured to
        # pass on error is not a guardrail pipeline. The field exists so
        # the value is visible in configuration, not so it can change.
        problems.append(f"{where}.fail_mode: must be 'closed' (COWORK_ZONE.md §8)")
    if not guardrails.enabled:
        problems.append(f"{where}.enabled: at least one guardrail must run")
    if len(set(guardrails.enabled)) != len(guardrails.enabled):
        problems.append(f"{where}.enabled: duplicate guardrail")
    if guardrails.duplicate_window_seconds < 0:
        problems.append(f"{where}.duplicate_window_seconds: must not be negative")
    if guardrails.max_outbound_per_peer_hour < 1:
        problems.append(f"{where}.max_outbound_per_peer_hour: must be at least 1")
    return problems


def _validate_channels(channels: ChannelsConfig) -> list[str]:
    """Reject a rate limit that would not limit anything.

    A zero or negative burst makes every send wait forever; a
    non-positive refill makes the bucket never refill. Both are
    configuration mistakes that would look like the channel silently
    hanging, which is the worst way to discover them.
    """
    problems: list[str] = []
    telegram = channels.telegram
    where = "channels.telegram"
    if telegram.rate_limit.burst < 1:
        problems.append(f"{where}.rate_limit.burst: must be at least 1")
    if telegram.rate_limit.per_second <= 0:
        problems.append(f"{where}.rate_limit.per_second: must be positive")
    if telegram.poll_timeout_seconds < 0:
        problems.append(f"{where}.poll_timeout_seconds: must not be negative")
    if not telegram.adapter.strip():
        problems.append(f"{where}.adapter: must name an adapter")
    return problems


def _validate_watermarks(marks: ZoneWatermarks, where: str) -> list[str]:
    problems: list[str] = []
    if marks.queue_high <= 0:
        problems.append(f"{where}.watermarks.queue_high: must be positive")
    if marks.queue_resume < 0:
        problems.append(f"{where}.watermarks.queue_resume: must not be negative")
    if marks.queue_resume >= marks.queue_high:
        # Equal thresholds are the flapping case two thresholds exist to
        # avoid; inverted thresholds would never resume.
        problems.append(
            f"{where}.watermarks: queue_resume must be below queue_high "
            f"({marks.queue_resume} >= {marks.queue_high})"
        )
    return problems


def _validate_quotas(quotas: ZoneQuotas, where: str) -> list[str]:
    problems: list[str] = []
    if quotas.max_llm_spend_usd_per_day < 0:
        problems.append(f"{where}.quotas.max_llm_spend_usd_per_day: must not be negative")
    if quotas.max_outbound_per_hour < 0:
        problems.append(f"{where}.quotas.max_outbound_per_hour: must not be negative")
    if quotas.max_outbound_per_day < 0:
        problems.append(f"{where}.quotas.max_outbound_per_day: must not be negative")
    if quotas.max_outbound_per_day < quotas.max_outbound_per_hour:
        problems.append(
            f"{where}.quotas: max_outbound_per_day must be at least "
            "max_outbound_per_hour"
        )
    return problems


# ---------------------------------------------------------------------------
# The configuration document
# ---------------------------------------------------------------------------

DEFAULT_ZONE_NAME = "main"

DEFAULT_CONFIG = CoworkConfig(
    # ---------------------------------------------------------------
    # Rollout, lock 1 of 3 (SECURITY.md §6d). The channel polls; the
    # other two locks stay shut in what is committed.
    #
    # owner_chat_id is deliberately NOT set here. It is one person's
    # Telegram chat id — an identifier rather than a secret, but a
    # personal one, and a value committed to a repository is a value in
    # that repository forever. It is supplied per-installation through
    # the JARVIS_TELEGRAM_OWNER_CHAT_ID environment variable instead,
    # which also makes the committed default the safe one: a checkout
    # with no environment set runs in observe-only mode.
    # ---------------------------------------------------------------
    channels=ChannelsConfig(telegram=TelegramChannelConfig(enabled=True)),
    zones=(
        ZoneConfig(
            name=DEFAULT_ZONE_NAME,
            enabled=True,
            timezone="UTC",
            # §20 open decision 5 asks whether Instagram and Telegram
            # share one zone or get one each. Still undecided, and only
            # one channel exists — so one zone, holding the two test
            # doubles that stand in for the member agents until Phase 2.
            # The choice costs nothing to revisit: zones are rows, and
            # adding one is configuration.
            members=("EchoAgent", "ObserverAgent"),
        ),
    ),
)


def load_cowork_config(config: CoworkConfig | None = None) -> CoworkConfig:
    """Validate and return the configuration. Raises on any problem.

    ``config`` defaults to ``DEFAULT_CONFIG``; tests and the composition
    root pass their own. This is the "validated at startup" of §16 — the
    caller is ``backend/bootstrap.py``, and a failure here stops the
    process rather than starting a zone on unchecked settings.
    """
    resolved = config if config is not None else DEFAULT_CONFIG
    problems = resolved.validate()
    if problems:
        raise CoworkConfigError(problems)
    return resolved


def with_zone(config: CoworkConfig, zone: ZoneConfig) -> CoworkConfig:
    """Return a copy of ``config`` with ``zone`` added or replaced.

    Configuration is immutable, so composing it means copying it. Used
    by tests and by any caller assembling configuration programmatically.
    """
    others = tuple(existing for existing in config.zones if existing.name != zone.name)
    return replace(config, zones=(*others, zone))
