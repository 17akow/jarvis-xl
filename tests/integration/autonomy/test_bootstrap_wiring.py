"""The composition root actually builds the autonomy stack.

Telegram ships disabled, so the default startup path never constructs the
agent, the guardrails or the control plane. Wiring that only runs in
production is wiring nobody has run — which is why ``create_app`` takes a
cowork configuration, and why this file exists.

These are boot tests, not behaviour tests: the behaviour is covered
against a hand-built stack in ``test_earned_autonomy.py``. What is proven
here is that the same objects can be assembled by the real composition
root, in the real order, without a keychain entry or a network call.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from config.cowork import (
    DEFAULT_CONFIG,
    ChannelsConfig,
    RateLimitConfig,
    SeededPeer,
    TelegramChannelConfig,
)
from fastapi.testclient import TestClient
from tests.fixtures.fake_provider import FakeProvider
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.bootstrap import create_app
from backend.core.interfaces import ChannelName, PeerTier

pytestmark = pytest.mark.integration

OWNER = "7000000"


def _cowork_config(*, owner_chat_id: str | None = OWNER, peers=()):
    return replace(
        DEFAULT_CONFIG,
        channels=ChannelsConfig(
            telegram=TelegramChannelConfig(
                enabled=True,
                owner_chat_id=owner_chat_id,
                # A credential name the keychain does not hold. Without
                # this the adapter resolves a REAL bot token if the
                # developer happens to have stored one, and the polling
                # loop then reaches the real Telegram API — consuming
                # the owner's actual updates and advancing the offset.
                # A test must not be able to eat production messages.
                adapter="telegram_bot_absent_in_tests",
                rate_limit=RateLimitConfig(burst=2, per_second=1.0),
                poll_timeout_seconds=0,
            )
        ),
        autonomy=replace(DEFAULT_CONFIG.autonomy, peers=peers),
    )


def _app(tmp_path: Path, cowork_config):
    return create_app(
        providers={"gemini": FakeProvider(), "claude": FakeProvider()},  # type: ignore[dict-item]
        db_path=tmp_path / "app.db",
        voice_manager=FakeVoiceManager(),
        wake_word_enabled=False,
        cowork_config=cowork_config,
    )


class TestTheStackAssembles:
    def test_the_app_starts_with_telegram_and_an_owner(self, tmp_path: Path) -> None:
        """No bot token is stored in the test environment. That must not
        stop the app: the adapter resolves lazily, so a missing credential
        degrades the channel and nothing else."""
        with TestClient(_app(tmp_path, _cowork_config())) as client:
            assert client.get("/health").status_code == 200

    def test_the_channels_endpoint_reports_the_missing_credential(
        self, tmp_path: Path
    ) -> None:
        """The difference between "unconfigured" and "broken" should be
        readable, not inferred."""
        with TestClient(_app(tmp_path, _cowork_config())) as client:
            body = client.get("/api/v1/cowork/channels").json()["data"]
            assert body["count"] == 1
            telegram = body["channels"][0]
            assert telegram["channel"] == "telegram"
            assert "send_text" in telegram["capabilities"]
            # Unhealthy, and specifically for the credential rather than
            # for the network: the adapter refuses before any HTTP call.
            assert telegram["status"] == "unhealthy"
            assert "credential" in str(telegram["checks"]).lower()

    def test_the_app_starts_with_telegram_but_no_owner(self, tmp_path: Path) -> None:
        """Nowhere to deliver a draft and nobody authorized to command:
        the agent is not wired, and the rest of the channel layer is
        unaffected."""
        with TestClient(_app(tmp_path, _cowork_config(owner_chat_id=None))) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/api/v1/cowork/channels").json()["data"]["count"] == 1


class TestStartupSeeding:
    def test_the_owner_thread_is_seeded(self, tmp_path: Path) -> None:
        """Outbound refuses to send into a thread that has never received
        a message. Without this seed a fresh install swallows the first
        draft."""
        app = _app(tmp_path, _cowork_config())
        with TestClient(app):
            pass
        _assert_row(
            tmp_path / "app.db",
            "SELECT COUNT(*) AS n FROM channel_threads WHERE external_thread_id = ?",
            (OWNER,),
            expected=1,
        )

    def test_configured_peers_are_seeded_with_their_tier(self, tmp_path: Path) -> None:
        config = _cowork_config(
            peers=(
                SeededPeer(channel=str(ChannelName.TELEGRAM), peer_id="42", tier="A"),
                SeededPeer(channel=str(ChannelName.TELEGRAM), peer_id="43", tier="B"),
            )
        )
        app = _app(tmp_path, config)
        with TestClient(app):
            pass
        _assert_row(
            tmp_path / "app.db",
            "SELECT COUNT(*) AS n FROM peer_tiers WHERE tier = ?",
            (PeerTier.A,),
            expected=1,
        )
        _assert_row(
            tmp_path / "app.db",
            "SELECT COUNT(*) AS n FROM peer_tiers",
            (),
            expected=2,
        )

    def test_seeding_twice_does_not_reset_measured_state(self, tmp_path: Path) -> None:
        """A restart must not restart shadow mode."""
        import sqlite3

        config = _cowork_config(
            peers=(SeededPeer(channel=str(ChannelName.TELEGRAM), peer_id="42", tier="A"),)
        )
        with TestClient(_app(tmp_path, config)):
            pass

        connection = sqlite3.connect(tmp_path / "app.db")
        connection.execute(
            "UPDATE peer_tiers SET agreement_rate = 0.93, sample_size = 31 WHERE peer_id = '42'"
        )
        connection.commit()
        connection.close()

        with TestClient(_app(tmp_path, config)):
            pass

        _assert_row(
            tmp_path / "app.db",
            "SELECT sample_size AS n FROM peer_tiers WHERE peer_id = '42'",
            (),
            expected=31,
        )


def _assert_row(db_path: Path, sql: str, params: tuple, *, expected: int) -> None:
    import sqlite3

    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(sql, params).fetchone()
        assert row is not None and row[0] == expected, (sql, row)
    finally:
        connection.close()
