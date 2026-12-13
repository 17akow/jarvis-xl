"""Unit tests for backend.security.secrets and its log-redaction integration.

Uses ``monkeypatch`` on ``keyring.get_password``/``set_password`` rather
than touching the real OS keychain — hitting the actual macOS Keychain
from a unit test would be a non-hermetic side effect on the developer's
machine and wouldn't run at all in an environment without one.
"""

from __future__ import annotations

import logging

import pytest

import backend.core.logging as core_logging
from backend.core.logging import _JsonFormatter, register_secret
from backend.security.secrets import MissingAPIKeyError, get_api_key, set_api_key


@pytest.fixture(autouse=True)
def _isolated_secret_registry() -> None:
    """Redaction state is process-global by design (see core/logging.py's
    docstring) — reset it around each test so tests don't leak secrets
    into each other.
    """
    core_logging._known_secrets.clear()


def _make_record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )


class TestGetApiKey:
    def test_raises_actionable_error_when_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("backend.security.secrets.keyring.get_password", lambda *_: None)

        with pytest.raises(MissingAPIKeyError) as exc_info:
            get_api_key("gemini")

        assert "scripts/setup/store_api_key.py gemini" in str(exc_info.value)

    def test_returns_stored_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.secrets.keyring.get_password", lambda *_a: "fake-secret-key"
        )

        assert get_api_key("gemini") == "fake-secret-key"

    def test_registers_key_for_log_redaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.secrets.keyring.get_password", lambda *_a: "fake-secret-key"
        )

        get_api_key("gemini")

        output = _JsonFormatter().format(_make_record("using fake-secret-key to authenticate"))
        assert "fake-secret-key" not in output
        assert "***REDACTED***" in output


class TestSetApiKey:
    def test_stores_via_keyring(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            "backend.security.secrets.keyring.set_password",
            lambda service, name, key: calls.append((service, name, key)),
        )

        set_api_key("gemini", "fake-secret-key")

        assert calls == [("jarvis", "gemini_api_key", "fake-secret-key")]

    def test_registers_key_for_log_redaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("backend.security.secrets.keyring.set_password", lambda *_a: None)

        set_api_key("gemini", "fake-secret-key")

        output = _JsonFormatter().format(_make_record("stored fake-secret-key successfully"))
        assert "fake-secret-key" not in output
        assert "***REDACTED***" in output


class TestSecretRedaction:
    def test_registered_secret_is_masked_wherever_it_appears(self) -> None:
        register_secret("fake-key-abc123")

        output = _JsonFormatter().format(_make_record("using key fake-key-abc123 to authenticate"))

        assert "fake-key-abc123" not in output
        assert "***REDACTED***" in output

    def test_blank_value_is_not_registered(self) -> None:
        register_secret("   ")

        # A blank "secret" must not turn into a global replace-everything
        # rule — every log line should still contain readable content.
        output = _JsonFormatter().format(_make_record("ordinary log line"))
        assert "ordinary log line" in output
