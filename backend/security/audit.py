"""Hash-chained, append-only security audit log (Phase 2B, hardened 2B2).

SECURITY.md §20: "Every privileged action is logged... Audit logs must
be immutable." This is the trail that answers "what did JARVIS actually
do?" — every tool decision (allowed / approved / denied / blocked) and
outcome is recorded here.

Distinct from ``backend/core/logging.py``: that is debug/observability
output; THIS is a security record (different stream, ``logs/audit/``).

**Immutability — stated honestly (2B2 upgrade).** Two mechanisms, at two
strengths:

  1. Append-only *by construction* (2B): the only write method is
     ``record()`` — no update/delete/clear/truncate anywhere — and the
     file is opened only in append mode. Prevents accidental/in-process
     rewriting.
  2. Hash-chaining (2B2): each record stores the SHA-256 of the previous
     record (``prev_hash``) plus a hash of its own content
     (``entry_hash``). Editing or deleting any earlier line changes that
     line's content hash and breaks every ``prev_hash`` link after it.
     ``verify_audit_chain()`` walks the file and reports the first break.

**What this does and does NOT guarantee — the honest distinction.**
Hash-chaining makes tampering *detectable*. The 2D upgrade makes it
detectable *even against someone who knows the algorithm*:

  - **No key (SHA-256, the 2B2 behavior, kept for keyless callers/tests):**
    catches a careless edit or a deleted line, but a determined local
    attacker with write access could edit a line and recompute every
    subsequent hash to produce a chain that re-verifies, because the hash
    uses no secret.
  - **With an HMAC key (2D, production):** each chain value is
    ``HMAC-SHA256(key, content)``. Forging a re-verifying chain now
    requires the key, not just the algorithm. JARVIS keeps that key in the
    OS keychain (``backend.security.secrets.get_or_create_hmac_key``),
    never writes it to the log, and never passes it into the command
    sandbox's environment — and no allowlisted sandbox command can read
    the keychain. So Claude Code's own governed actions, running
    sandboxed, cannot forge the record of what they did.

Honest scope, still: on single-user macOS a same-user process is not
cryptographically barred from the keychain; the protection is that the
key never enters the sandbox and the sandbox's allowlist has no
keychain-reading tool. This is *materially* stronger than 2B2's keyless
chain, and remains "detectable," not an absolute "impossible."

Secrets never reach this log: content is redacted (the same
``redact_secrets`` the debug log uses) BEFORE it is hashed and written,
so the stored line and its hash are consistent and secret-free.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from backend.core.logging import get_correlation_id, redact_secrets

_DEFAULT_AUDIT_PATH = Path(__file__).resolve().parents[2] / "logs" / "audit" / "audit.log"
_GENESIS_HASH = "0" * 64

AuditDecision = Literal["allow", "approved", "denied", "blocked"]
AuditOutcome = Literal["success", "error", "refused"]


def _canonical(obj: dict[str, object]) -> str:
    """Deterministic JSON: sorted keys, tight separators. Both the writer
    and ``verify_audit_chain`` serialize through this so a round trip
    reproduces byte-for-byte and the hash is reproducible.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """One security-relevant event. Covers SECURITY.md §20 (user,
    timestamp, action, component, status) plus tool context (tool,
    operation, resolved target, decision, outcome, duration).
    """

    tool: str
    operation: str
    decision: AuditDecision
    outcome: AuditOutcome
    target: str
    """Safe-to-log description of the resolved target (e.g. a resolved
    absolute path). Never a secret's contents; still passed through
    redaction as a backstop."""
    reason: str
    duration_ms: float
    permissions: tuple[str, ...] = ()
    #: Single local user for now — no auth/role layer yet (deferred).
    user: str = "local"
    component: str = "ToolManager"


@dataclass(frozen=True, slots=True)
class AuditChainResult:
    """Outcome of ``verify_audit_chain``. ``intact`` is True only if every
    record's content hash matches and every link is continuous.
    ``broken_at_line`` is the 1-based line number of the first break (or
    ``None`` when intact), and ``detail`` explains it.
    """

    intact: bool
    records_checked: int
    broken_at_line: int | None = None
    detail: str = "chain intact"


def _content_hash(content: str, key: bytes | None) -> str:
    """The chain value for one record. Keyed HMAC-SHA256 when a key is
    given (2D, tamper requires the key); plain SHA-256 otherwise (the 2B2
    keyless behavior, kept so existing callers/tests are unchanged).
    """
    data = content.encode("utf-8")
    if key is not None:
        return hmac.new(key, data, hashlib.sha256).hexdigest()
    return hashlib.sha256(data).hexdigest()


class AuditLog:
    """Append-only, hash-chained audit sink. Construct once (see
    ``backend/bootstrap.py``) and share. The path is not a security
    boundary — only *where* records go — so injecting it (tests) is not a
    bypass. There is intentionally no update/delete/clear/truncate; only
    ``record()``.
    """

    def __init__(self, path: Path | None = None, *, hmac_key: bytes | None = None) -> None:
        self._path = path or _DEFAULT_AUDIT_PATH
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._hmac_key = hmac_key
        # Seed the chain from the existing tail so a restart continues the
        # same chain rather than forking a new one.
        self._last_hash = self._read_last_hash()

    def _read_last_hash(self) -> str:
        if not self._path.exists():
            return _GENESIS_HASH
        last = _GENESIS_HASH
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                with contextlib.suppress(json.JSONDecodeError):
                    last = json.loads(line).get("entry_hash", last)
        return last

    def record(self, entry: AuditEntry) -> None:
        """Append one hash-chained entry as a JSON line, under an exclusive
        file lock.

        **Cross-process safe (2D).** Model B has THREE processes appending
        to one audit log — the backend, the PreToolUse gate hook, and the
        governed MCP server. A cached in-memory ``_last_hash`` would fork
        the chain when they interleave. So the lock is taken, the previous
        hash is re-read from disk *under the lock* (authoritative), the
        entry is appended, and the lock released — producing a single valid
        linear chain no matter how many processes write. Only ``record()``
        writes, and only in append mode, so earlier lines can't be
        rewritten.
        """
        with self._path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                prev_hash = self._read_last_hash()  # authoritative, under lock
                content_dict = {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "correlation_id": get_correlation_id(),
                    **asdict(entry),
                    "prev_hash": prev_hash,
                }
                # Redact BEFORE hashing so stored bytes and hash agree.
                content = redact_secrets(_canonical(content_dict))
                entry_hash = _content_hash(content, self._hmac_key)

                stored = json.loads(content)
                stored["entry_hash"] = entry_hash
                handle.write(_canonical(stored) + "\n")
                handle.flush()
                self._last_hash = entry_hash
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def verify_audit_chain(path: Path, *, hmac_key: bytes | None = None) -> AuditChainResult:
    """Walk the audit file and verify the hash chain. Reports the first
    line where either a record's own content hash doesn't match (the
    record was altered) or its ``prev_hash`` doesn't match the previous
    record's ``entry_hash`` (a line was inserted/deleted/reordered).

    Pass the same ``hmac_key`` the log was written with (2D). Verifying a
    keyed chain WITHOUT the key (or with the wrong key) fails — which is
    the point: forging a re-verifying chain requires the key.

    A missing file or an empty file is treated as an intact (empty) chain.
    """
    if not path.exists():
        return AuditChainResult(intact=True, records_checked=0)

    expected_prev = _GENESIS_HASH
    checked = 0
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        checked += 1
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return AuditChainResult(False, checked, lineno, "line is not valid JSON")

        stored_hash = obj.pop("entry_hash", None)
        if not isinstance(stored_hash, str):
            return AuditChainResult(False, checked, lineno, "record has no entry_hash")

        recomputed = _content_hash(_canonical(obj), hmac_key)
        if recomputed != stored_hash:
            return AuditChainResult(
                False, checked, lineno, "content hash mismatch — record was altered"
            )
        if obj.get("prev_hash") != expected_prev:
            return AuditChainResult(
                False, checked, lineno, "prev_hash break — a record was inserted/deleted/reordered"
            )
        expected_prev = stored_hash

    return AuditChainResult(intact=True, records_checked=checked)


def read_recent_entries(path: Path, *, limit: int) -> list[dict[str, object]]:
    """Return the last ``limit`` audit entries, newest first (Phase 7's
    HUD activity trail). Pure read, no side effects, no chain
    verification — this answers "what happened recently," not "is the
    log intact" (that remains ``verify_audit_chain``'s separate job).

    Each entry's content was already secret-redacted BEFORE it was
    written (``record()`` redacts, then hashes) — this function returns
    that already-safe text as-is. The hash-chain-internal fields
    (``entry_hash``/``prev_hash``) are stripped: they verify integrity,
    they are not owner-facing activity and would just be noise here.
    """
    if not path.exists() or limit <= 0:
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    recent: list[dict[str, object]] = []
    for raw in reversed(lines[-limit:]):
        with contextlib.suppress(json.JSONDecodeError):
            entry = json.loads(raw)
            if isinstance(entry, dict):
                entry.pop("entry_hash", None)
                entry.pop("prev_hash", None)
                recent.append(entry)
    return recent
