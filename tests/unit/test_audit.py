"""Audit log (Phase 2B, Task 4/8): append-only by construction, secrets
masked, records every field. Plus 2B2 hash-chaining tamper detection.
"""

from __future__ import annotations

import json
from pathlib import Path

import backend.core.logging as core_logging
from backend.security.audit import AuditEntry, AuditLog, verify_audit_chain


def _entry(**overrides: object) -> AuditEntry:
    base = {
        "tool": "filesystem_read",
        "operation": "read",
        "decision": "allow",
        "outcome": "success",
        "target": "/ws/a.txt",
        "reason": "L0_read_only is auto-approved",
        "duration_ms": 1.5,
    }
    base.update(overrides)
    return AuditEntry(**base)  # type: ignore[arg-type]


def _read_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


class TestAppendOnly:
    def test_record_appends_one_line_per_call(self, tmp_path: Path) -> None:
        log = AuditLog(tmp_path / "audit.log")
        log.record(_entry(operation="read"))
        log.record(_entry(operation="list"))

        lines = _read_lines(tmp_path / "audit.log")
        assert [entry["operation"] for entry in lines] == ["read", "list"]

    def test_has_no_mutation_methods_at_all(self, tmp_path: Path) -> None:
        """Immutability by construction: the ONLY write surface is
        record(). There must be no update/delete/clear/truncate lever.
        """
        log = AuditLog(tmp_path / "audit.log")
        for forbidden in ("update", "delete", "clear", "truncate", "remove", "edit"):
            assert not hasattr(log, forbidden)

    def test_second_record_does_not_overwrite_the_first(self, tmp_path: Path) -> None:
        log = AuditLog(tmp_path / "audit.log")
        log.record(_entry(target="/ws/first.txt"))
        first_only = (tmp_path / "audit.log").read_text()
        log.record(_entry(target="/ws/second.txt"))
        after = (tmp_path / "audit.log").read_text()

        assert after.startswith(first_only)  # earlier content is intact, only appended to


class TestFields:
    def test_records_all_documented_fields(self, tmp_path: Path) -> None:
        log = AuditLog(tmp_path / "audit.log")
        log.record(
            _entry(
                decision="blocked",
                outcome="refused",
                permissions=("filesystem.read",),
            )
        )
        (record,) = _read_lines(tmp_path / "audit.log")

        for key in (
            "timestamp",
            "correlation_id",
            "tool",
            "operation",
            "decision",
            "outcome",
            "target",
            "reason",
            "duration_ms",
            "permissions",
            "user",
            "component",
        ):
            assert key in record
        assert record["decision"] == "blocked"
        assert record["outcome"] == "refused"
        assert record["component"] == "ToolManager"


class TestSecretMasking:
    def test_a_registered_secret_never_reaches_the_audit_file(self, tmp_path: Path) -> None:
        core_logging._known_secrets.clear()
        core_logging.register_secret("super-secret-token-xyz")
        try:
            log = AuditLog(tmp_path / "audit.log")
            # Even if a secret somehow ends up in a field, redaction catches it.
            log.record(_entry(reason="leaked super-secret-token-xyz here"))
            raw = (tmp_path / "audit.log").read_text()
        finally:
            core_logging._known_secrets.clear()

        assert "super-secret-token-xyz" not in raw
        assert "***REDACTED***" in raw


class TestHashChain:
    def test_clean_chain_verifies_intact(self, tmp_path: Path) -> None:
        log = AuditLog(tmp_path / "audit.log")
        for i in range(5):
            log.record(_entry(operation=f"op{i}"))

        result = verify_audit_chain(tmp_path / "audit.log")
        assert result.intact is True
        assert result.records_checked == 5
        assert result.broken_at_line is None

    def test_editing_an_earlier_line_is_detected(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        log = AuditLog(path)
        for i in range(4):
            log.record(_entry(operation=f"op{i}", target=f"/ws/{i}.txt"))

        # Tamper: rewrite line 2's target in place.
        lines = path.read_text().splitlines()
        obj = json.loads(lines[1])
        obj["target"] = "/ws/HACKED.txt"
        lines[1] = json.dumps(obj)
        path.write_text("\n".join(lines) + "\n")

        result = verify_audit_chain(path)
        assert result.intact is False
        assert result.broken_at_line == 2

    def test_deleting_a_line_breaks_the_chain(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        log = AuditLog(path)
        for i in range(4):
            log.record(_entry(operation=f"op{i}"))

        # Delete line 2 — line 3's prev_hash now points at a missing record.
        lines = path.read_text().splitlines()
        del lines[1]
        path.write_text("\n".join(lines) + "\n")

        result = verify_audit_chain(path)
        assert result.intact is False
        assert result.broken_at_line == 2  # first line whose prev_hash no longer matches

    def test_chain_continues_across_a_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "audit.log"
        AuditLog(path).record(_entry(operation="before-restart"))
        # New AuditLog instance (simulating a process restart) must seed from
        # the tail and keep the chain, not fork a fresh genesis.
        AuditLog(path).record(_entry(operation="after-restart"))

        assert verify_audit_chain(path).intact is True

    def test_empty_or_missing_log_is_intact(self, tmp_path: Path) -> None:
        assert verify_audit_chain(tmp_path / "nonexistent.log").intact is True
