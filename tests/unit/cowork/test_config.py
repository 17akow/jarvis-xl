"""Configuration validation (COWORK_ZONE.md §16, CONFIGURATION.md).

§16 requires the cowork configuration be "validated at startup". These
assert that invalid configuration is actually rejected — a validator
that silently passes bad input is worse than none, because it makes the
misconfiguration look approved.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from config.cowork import (
    AUTONOMY_LEVELS,
    DEFAULT_CONFIG,
    PEER_TIERS,
    AutonomyConfig,
    ChannelsConfig,
    CoworkConfig,
    CoworkConfigError,
    GuardrailsConfig,
    RateLimitConfig,
    SeededPeer,
    TelegramChannelConfig,
    ZoneConfig,
    ZoneQuotas,
    ZoneWatermarks,
    load_cowork_config,
    with_zone,
)


def _problems(config: CoworkConfig) -> str:
    return " | ".join(config.validate())


class TestTheShippedDefault:
    def test_the_default_configuration_is_valid(self) -> None:
        # If this fails the application cannot start at all.
        assert DEFAULT_CONFIG.validate() == ()
        assert load_cowork_config() is DEFAULT_CONFIG

    def test_the_default_zone_carries_the_test_doubles(self) -> None:
        zone = DEFAULT_CONFIG.zone("main")
        assert zone is not None
        # EchoAgent from Phase 0, ObserverAgent from Phase 1. Both are
        # stand-ins until the real member agents arrive in Phase 2.
        assert zone.members == ("EchoAgent", "ObserverAgent")
        assert zone.enabled

    def test_the_default_contains_no_secret_shaped_values(self) -> None:
        # PROJECT_RULES §14 / SECURITY.md §6 / §16: never a credential
        # here. A structural check, so a future edit that pastes a token
        # into a default fails the build rather than shipping it.
        #
        # Two fields are excluded, both for the same reason and both as
        # narrowly as possible: they are VOCABULARY, not values.
        # autonomy.denylist_topics exists to *name* the topics an
        # autonomous reply must not touch, so it necessarily contains
        # "password", "otp" and "credential"; guardrails.enabled names
        # SecretLeakGuard. Scanning either would mean a permanently
        # failing build or a denylist that cannot say what it blocks.
        # Every other field, including every future one, is still
        # scanned — and the test below keeps the exclusions from becoming
        # holes.
        scanned = replace(
            DEFAULT_CONFIG,
            autonomy=replace(DEFAULT_CONFIG.autonomy, denylist_topics=()),
            guardrails=replace(DEFAULT_CONFIG.guardrails, enabled=("PromptInjectionGuard",)),
        )
        rendered = repr(scanned).lower()
        for forbidden in ("token", "secret", "api_key", "apikey", "password", "bearer"):
            assert forbidden not in rendered

    def test_the_excluded_fields_still_contain_what_they_should(self) -> None:
        # Guards the exclusions above: if a future edit empties the
        # denylist or drops the secret guard, the carve-outs become holes.
        assert {"otp", "password", "credential"} <= set(
            DEFAULT_CONFIG.autonomy.denylist_topics
        )
        assert "SecretLeakGuard" in DEFAULT_CONFIG.guardrails.enabled


class TestZoneValidation:
    def test_an_empty_zone_list_is_rejected(self) -> None:
        assert "at least one zone" in _problems(CoworkConfig(zones=()))

    def test_a_blank_zone_name_is_rejected(self) -> None:
        assert "non-empty name" in _problems(CoworkConfig(zones=(ZoneConfig(name="  "),)))

    def test_duplicate_zone_names_are_rejected(self) -> None:
        # The name is the lookup key and is UNIQUE in the schema; without
        # this the failure surfaces as an opaque database error later.
        config = CoworkConfig(zones=(ZoneConfig(name="dup"), ZoneConfig(name="dup")))
        assert "duplicate zone name" in _problems(config)

    def test_an_unknown_timezone_is_rejected(self) -> None:
        config = CoworkConfig(zones=(ZoneConfig(name="z", timezone="Mars/Olympus"),))
        assert "unknown timezone" in _problems(config)

    def test_a_real_timezone_is_accepted(self) -> None:
        config = CoworkConfig(zones=(ZoneConfig(name="z", timezone="Asia/Tashkent"),))
        assert config.validate() == ()

    def test_duplicate_members_are_rejected(self) -> None:
        config = CoworkConfig(zones=(ZoneConfig(name="z", members=("A", "A")),))
        assert "duplicate member" in _problems(config)

    def test_a_blank_member_name_is_rejected(self) -> None:
        config = CoworkConfig(zones=(ZoneConfig(name="z", members=("A", " ")),))
        assert "member names must be non-empty" in _problems(config)

    @pytest.mark.parametrize(
        ("field", "value", "expected"),
        [
            ("lease_seconds", 0, "lease_seconds"),
            ("lease_seconds", -1, "lease_seconds"),
            ("surface_lock_seconds", 0, "surface_lock_seconds"),
            ("worker_concurrency", 0, "worker_concurrency"),
            ("poll_interval_seconds", 0, "poll_interval_seconds"),
        ],
    )
    def test_non_positive_timings_are_rejected(
        self, field: str, value: float, expected: str
    ) -> None:
        config = CoworkConfig(zones=(ZoneConfig(name="z", **{field: value}),))
        assert expected in _problems(config)


class TestWatermarks:
    def test_resume_at_or_above_high_is_rejected(self) -> None:
        # Equal thresholds are the flapping case two thresholds exist to
        # prevent; inverted ones would never resume accepting work.
        for resume in (100, 150):
            config = CoworkConfig(
                zones=(
                    ZoneConfig(
                        name="z",
                        watermarks=ZoneWatermarks(queue_high=100, queue_resume=resume),
                    ),
                )
            )
            assert "queue_resume must be below queue_high" in _problems(config)

    def test_a_non_positive_high_watermark_is_rejected(self) -> None:
        config = CoworkConfig(
            zones=(ZoneConfig(name="z", watermarks=ZoneWatermarks(queue_high=0)),)
        )
        assert "queue_high" in _problems(config)

    def test_sensible_watermarks_pass(self) -> None:
        config = CoworkConfig(
            zones=(
                ZoneConfig(
                    name="z", watermarks=ZoneWatermarks(queue_high=200, queue_resume=25)
                ),
            )
        )
        assert config.validate() == ()


class TestQuotas:
    def test_negative_quotas_are_rejected(self) -> None:
        config = CoworkConfig(
            zones=(ZoneConfig(name="z", quotas=ZoneQuotas(max_outbound_per_hour=-1)),)
        )
        assert "must not be negative" in _problems(config)

    def test_a_daily_cap_below_the_hourly_cap_is_rejected(self) -> None:
        # Otherwise the daily cap is unreachable and the hourly one is a
        # lie about what the zone will actually send.
        config = CoworkConfig(
            zones=(
                ZoneConfig(
                    name="z",
                    quotas=ZoneQuotas(max_outbound_per_hour=100, max_outbound_per_day=10),
                ),
            )
        )
        assert "max_outbound_per_day must be at least" in _problems(config)


class TestLoading:
    def test_loading_invalid_configuration_raises_rather_than_degrading(self) -> None:
        # Fatal on purpose: a zone running on unvalidated configuration is
        # worse than a process that refuses to start.
        with pytest.raises(CoworkConfigError):
            load_cowork_config(CoworkConfig(zones=()))

    def test_every_problem_is_reported_at_once(self) -> None:
        # So a bad file is fixed in one pass, not one restart per mistake.
        broken = CoworkConfig(
            zones=(
                ZoneConfig(
                    name="",
                    timezone="Nowhere/Nothing",
                    members=("A", "A"),
                    lease_seconds=0,
                    worker_concurrency=0,
                ),
            )
        )
        with pytest.raises(CoworkConfigError) as caught:
            load_cowork_config(broken)
        assert len(caught.value.problems) >= 5

    def test_problems_name_the_offending_field(self) -> None:
        broken = CoworkConfig(zones=(ZoneConfig(name="z", lease_seconds=-1),))
        with pytest.raises(CoworkConfigError) as caught:
            load_cowork_config(broken)
        assert any("zones[0].lease_seconds" in problem for problem in caught.value.problems)


class TestComposition:
    def test_with_zone_adds_without_mutating_the_original(self) -> None:
        extended = with_zone(DEFAULT_CONFIG, ZoneConfig(name="second"))
        assert {zone.name for zone in extended.zones} == {"main", "second"}
        assert {zone.name for zone in DEFAULT_CONFIG.zones} == {"main"}

    def test_with_zone_replaces_a_zone_of_the_same_name(self) -> None:
        replaced = with_zone(DEFAULT_CONFIG, ZoneConfig(name="main", lease_seconds=99))
        assert len(replaced.zones) == 1
        zone = replaced.zone("main")
        assert zone is not None
        assert zone.lease_seconds == 99

    def test_disabled_zones_are_excluded_from_enabled_zones(self) -> None:
        config = with_zone(DEFAULT_CONFIG, ZoneConfig(name="off", enabled=False))
        assert {zone.name for zone in config.enabled_zones} == {"main"}
        assert config.validate() == ()


class TestChannelsSection:
    """§16's ``channels`` section, load-bearing from Phase 1.

    A rate limit that cannot limit is the failure worth catching here: a
    zero burst makes every send wait forever and a zero refill makes the
    bucket never refill, and both look like the channel silently hanging
    rather than like a configuration mistake.
    """

    def test_the_remaining_safety_locks_are_shut(self) -> None:
        """`SECURITY.md` §6d's locks 2 and 3.

        Lock 1 (``enabled``) is deliberately open as of the staged
        rollout, so this test moved rather than being deleted: what it
        guards is the boundary, and the boundary is now these two. While
        they hold, an inbound message is recorded and observed and
        nothing is drafted, addressed or sent — regardless of what the
        channel is doing.

        If a future change opens either of these, it should be a
        deliberate step with its own verification, which is exactly what
        failing here forces.
        """
        assert DEFAULT_CONFIG.channels.telegram.owner_chat_id is None
        assert DEFAULT_CONFIG.autonomy.peers == ()

    def test_lock_one_is_open_and_that_is_the_only_one(self) -> None:
        # Recorded as an assertion rather than a comment so the rollout
        # state is visible in the suite: the channel polls, and nothing
        # downstream of it is wired.
        assert DEFAULT_CONFIG.channels.telegram.enabled is True

    def test_a_burst_below_one_is_rejected(self) -> None:
        config = replace(
            DEFAULT_CONFIG,
            channels=ChannelsConfig(
                telegram=TelegramChannelConfig(rate_limit=RateLimitConfig(burst=0))
            ),
        )
        assert "rate_limit.burst" in _problems(config)

    def test_a_non_positive_refill_is_rejected(self) -> None:
        config = replace(
            DEFAULT_CONFIG,
            channels=ChannelsConfig(
                telegram=TelegramChannelConfig(rate_limit=RateLimitConfig(per_second=0.0))
            ),
        )
        assert "rate_limit.per_second" in _problems(config)

    def test_an_unnamed_adapter_is_rejected(self) -> None:
        config = replace(
            DEFAULT_CONFIG,
            channels=ChannelsConfig(telegram=TelegramChannelConfig(adapter="  ")),
        )
        assert "channels.telegram.adapter" in _problems(config)

    def test_an_owner_chat_id_is_configuration_not_a_secret(self) -> None:
        # An identifier, the same kind of thing as a username — so it
        # belongs in config, unlike the bot token, which never may.
        config = replace(
            DEFAULT_CONFIG,
            channels=ChannelsConfig(
                telegram=TelegramChannelConfig(enabled=True, owner_chat_id="123456")
            ),
        )
        assert config.validate() == ()


class TestAutonomySection:
    """§7.2's table and §7.3's envelope, as configuration.

    The structural test here is the one that matters most: config
    duplicates the level and tier vocabularies as literals to keep
    /config free of backend imports, so a divergence from the enums must
    fail the build rather than produce a configuration nobody can
    express.
    """

    def test_the_vocabularies_match_the_enums_exactly(self) -> None:
        from backend.core.interfaces import AutonomyLevel, PeerTier

        assert set(AUTONOMY_LEVELS) == {str(level) for level in AutonomyLevel}
        assert set(PEER_TIERS) == {str(tier) for tier in PeerTier}

    def test_the_default_levels_are_section_7_2_verbatim(self) -> None:
        assert DEFAULT_CONFIG.autonomy.levels == {
            "A": "L3",
            "B": "L2",
            "unknown": "L1",
            "group": "L0",
        }

    def test_a_tier_with_no_level_is_rejected(self) -> None:
        """There is no sensible fallback for a missing autonomy level."""
        config = replace(
            DEFAULT_CONFIG, autonomy=AutonomyConfig(levels={"A": "L3", "B": "L2"})
        )
        problems = _problems(config)
        assert "no level configured for tier 'unknown'" in problems
        assert "no level configured for tier 'group'" in problems

    def test_an_unknown_level_is_rejected(self) -> None:
        config = replace(
            DEFAULT_CONFIG,
            autonomy=AutonomyConfig(
                levels={"A": "L9", "B": "L2", "unknown": "L1", "group": "L0"}
            ),
        )
        assert "unknown autonomy level" in _problems(config)

    def test_a_seeded_peer_with_an_unknown_tier_is_rejected(self) -> None:
        """A bad tier would silently resolve to the unknown-peer level —
        which looks like the whitelist working while it is being
        ignored."""
        config = replace(
            DEFAULT_CONFIG,
            autonomy=AutonomyConfig(
                peers=(SeededPeer(channel="telegram", peer_id="1", tier="VIP"),)
            ),
        )
        assert "unknown peer tier" in _problems(config)

    def test_a_peer_cannot_be_seeded_as_group(self) -> None:
        """'group' describes a thread shape, not a person."""
        config = replace(
            DEFAULT_CONFIG,
            autonomy=AutonomyConfig(
                peers=(SeededPeer(channel="telegram", peer_id="1", tier="group"),)
            ),
        )
        assert "'group' is a thread property" in _problems(config)

    def test_duplicate_peer_seeds_are_rejected(self) -> None:
        config = replace(
            DEFAULT_CONFIG,
            autonomy=AutonomyConfig(
                peers=(
                    SeededPeer(channel="telegram", peer_id="1", tier="A"),
                    SeededPeer(channel="telegram", peer_id="1", tier="B"),
                )
            ),
        )
        assert "duplicate seed" in _problems(config)

    def test_disclosure_is_on_by_default_for_every_tier(self) -> None:
        # §7.3 point 8 leaves this to the owner; recorded decision is on,
        # Tier A included.
        assert DEFAULT_CONFIG.autonomy.disclosure_enabled is True
        assert DEFAULT_CONFIG.autonomy.disclosure_footer.strip()

    def test_a_blank_footer_with_disclosure_on_is_rejected(self) -> None:
        config = replace(
            DEFAULT_CONFIG,
            autonomy=AutonomyConfig(disclosure_enabled=True, disclosure_footer="   "),
        )
        assert "disclosure_footer" in _problems(config)

    def test_a_threshold_outside_zero_to_one_is_rejected(self) -> None:
        for bad in (0.0, 1.5, -0.1):
            config = replace(DEFAULT_CONFIG, autonomy=AutonomyConfig(promotion_threshold=bad))
            assert "promotion_threshold" in _problems(config), bad


class TestGuardrailsSection:
    def test_the_eight_telegram_guardrails_are_enabled_by_default(self) -> None:
        assert DEFAULT_CONFIG.guardrails.enabled == (
            "PromptInjectionGuard",
            "SecretLeakGuard",
            "PIIGuard",
            "TopicDenylistGuard",
            "CommitmentGuard",
            "SentimentGuard",
            "DuplicateGuard",
            "QuotaGuard",
            # Last: it appends a constant, and a constant appended before
            # DuplicateGuard would make every short reply look duplicate.
            "DisclosureGuard",
        )
        # §8 rows 7 and 10 compare against Instagram artefacts.
        assert "BrandVoiceGuard" not in DEFAULT_CONFIG.guardrails.enabled
        assert "PlatformPolicyGuard" not in DEFAULT_CONFIG.guardrails.enabled

    def test_fail_open_is_rejected(self) -> None:
        """§8 is not ambiguous, and a pipeline that can be configured to
        pass on error is not a guardrail pipeline."""
        config = replace(DEFAULT_CONFIG, guardrails=GuardrailsConfig(fail_mode="open"))
        assert "fail_mode" in _problems(config)

    def test_an_empty_pipeline_is_rejected(self) -> None:
        config = replace(DEFAULT_CONFIG, guardrails=GuardrailsConfig(enabled=()))
        assert "at least one guardrail must run" in _problems(config)
