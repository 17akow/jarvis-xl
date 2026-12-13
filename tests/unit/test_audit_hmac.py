"""Audit HMAC upgrade (Phase 2D, Task 4).

The properties the brief demands, tested at the boundary:
  - a chain written WITH a key verifies WITH that key;
  - tampering by someone WITHOUT the key is detected — even if they
    recompute the altered record's hash with plain SHA-256 or a wrong key;
  - verifying a keyed chain without the key fails (you need the key);
  - the key never lands in the log file;
  - the keyless (SHA-256) path is unchanged (covered by test_audit.py).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import backend.core.logging as core_logging
from backend.core.logging import _JsonFormatter
from backend.security.audit import AuditEntry, AuditLog, verify_audit_chain
from backend.security.secrets import get_or_create_hmac_key


def _entry(**overrides: object) -> AuditEntry:
    base = {
        "tool": "claude_code",
        "operation": "grant.use",
        "decision": "allow",
        "outcome": "success",
        "target": "[proj]",
        "reason": "ran pytest",
        "duration_ms": 1.0,
    }
    base.update(overrides)
    return AuditEntry(**base)  # type: ignore[arg-type]


KEY = b"real-audit-hmac-key-0123456789abcdef"
WRONG = b"attacker-guessed-key-not-the-real-one"


class TestKeyedChain:
    def test_verifies_with_the_right_key(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        log = AuditLog(path, hmac_key=KEY)
        for i in range(4):
            log.record(_entry(operation=f"op{i}"))
        assert verify_audit_chain(path, hmac_key=KEY).intact is True

    def test_keyed_chain_does_not_verify_without_key(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        AuditLog(path, hmac_key=KEY).record(_entry())
        # No key -> recompute uses SHA-256 -> mismatch -> not intact.
        assert verify_audit_chain(path).intact is False

    def test_keyed_chain_does_not_verify_with_wrong_key(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        AuditLog(path, hmac_key=KEY).record(_entry())
        assert verify_audit_chain(path, hmac_key=WRONG).intact is False


class TestTamperWithoutKeyIsDetected:
    def test_edit_and_recompute_with_sha256_is_caught(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        log = AuditLog(path, hmac_key=KEY)
        for i in range(3):
            log.record(_entry(operation=f"op{i}", reason=f"r{i}"))

        # Attacker (no key) edits line 2 and recomputes its entry_hash the
        # only way they can — plain SHA-256 — hoping it re-verifies.
        lines = path.read_text().splitlines()
        obj = json.loads(lines[1])
        obj["reason"] = "TAMPERED"
        obj.pop("entry_hash")
        canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"))
        obj["entry_hash"] = hashlib.sha256(canonical.encode()).hexdigest()
        lines[1] = json.dumps(obj, sort_keys=True, separators=(",", ":"))
        path.write_text("\n".join(lines) + "\n")

        result = verify_audit_chain(path, hmac_key=KEY)
        assert result.intact is False
        assert result.broken_at_line == 2


class TestKeyNeverInLog:
    def test_key_bytes_absent_from_file(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        log = AuditLog(path, hmac_key=KEY)
        log.record(_entry())
        raw = path.read_bytes()
        assert KEY not in raw
        assert KEY.hex().encode() not in raw


class TestKeychainKey:
    @pytest.fixture(autouse=True)
    def _isolate(self) -> None:
        core_logging._known_secrets.clear()

    def test_creates_when_missing_then_reuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store: dict[tuple[str, str], str] = {}
        monkeypatch.setattr(
            "backend.security.secrets.keyring.get_password",
            lambda s, n: store.get((s, n)),
        )
        monkeypatch.setattr(
            "backend.security.secrets.keyring.set_password",
            lambda s, n, v: store.__setitem__((s, n), v),
        )
        first = get_or_create_hmac_key()
        assert isinstance(first, bytes) and len(first) == 64  # 32 bytes hex-encoded
        second = get_or_create_hmac_key()
        assert first == second  # persisted, not regenerated

    def test_key_is_registered_for_redaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.secrets.keyring.get_password", lambda *_a: "deadbeef" * 8
        )
        get_or_create_hmac_key()
        out = _JsonFormatter().format(
            __import__("logging").LogRecord("t", 20, __file__, 1, "key=" + "deadbeef" * 8, (), None)
        )
        assert "deadbeef" * 8 not in out
        assert "***REDACTED***" in out
