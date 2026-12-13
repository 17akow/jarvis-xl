"""Session grant (Phase 2D, Task 2) — a scoped, bounded, revocable
permission to run the *already-allowed* L2 actions of one Claude Code
session WITHOUT re-prompting for each one.

**What a grant is, and — more importantly — what it can NEVER be.** A
coding agent runs many L2 commands (``python``, ``npm``, ``pytest``,
writing files in the workspace); per-command approval doesn't scale, but
a blanket "approve everything" is unacceptable. The grant threads that
needle: it lets the already-permitted L2 actions proceed without a fresh
prompt each time, and NOTHING MORE.

  A grant can never turn a DENY into an ALLOW.

The un-grantable set — the hard credential blocklist, "never push to
main", and the program allowlist itself — is enforced *before* the grant
is ever consulted (see ``backend/security/command_policy.py`` and
``blocklist.py``, and the MCP server that calls them first). The grant is
a SEPARATE gate that can only *further restrict* (by ceiling or
revocation); there is deliberately no code path here that flips a
blocked action to allowed. ``authorize_action`` is only ever reached for
an action the absolute policy already permits.

**Bounded three ways** (any ceiling hit expires the grant; the next
action re-prompts):
  - a hard **action count** ceiling,
  - a **wall-clock** ceiling,
  - a **token/cost** ceiling (the same spirit as 2A/2A2's budget guard).

**Revocable**: the owner can revoke mid-session; revocation takes effect
before the next action.

**Why this is persistent state, kept small (per the brief).** The
PreToolUse hook and the governed MCP server run as separate OS processes
from the JARVIS backend (they are subprocesses of the ``claude`` process
JARVIS launches). They cannot share an in-memory object, so the grant is
a small JSON file the MCP server reads and updates under an exclusive
lock, and the backend writes to revoke. It holds NO secret (workspace
name, resolved root, ceilings, counters, revoked flag) — the scoped push
credential stays in the keychain, never here.

Every issuance, use, ceiling-hit, and revocation is recorded to the
hash-chained audit log (injected), so the whole session is auditable.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TextIO

from backend.security.audit import AuditEntry, AuditLog

_GRANT_TOOL = "claude_code"


@dataclass(frozen=True, slots=True)
class GrantCeilings:
    """The three hard ceilings. Conservative defaults; the caller sets
    them per run. ``max_tokens`` is a cost proxy (same reasoning as
    ``backend/services/budget.py`` — token-based, not a stale price table).
    """

    max_actions: int = 40
    wall_clock_seconds: float = 600.0
    max_tokens: int = 200_000


@dataclass(frozen=True, slots=True)
class SessionGrant:
    """Immutable snapshot of a grant's identity + ceilings. The mutable
    counters live in the on-disk record; this is what ``issue`` returns to
    the caller for reference.
    """

    grant_id: str
    workspace: str
    root: str
    ceilings: GrantCeilings
    issued_at: float


@dataclass(frozen=True, slots=True)
class GrantDecision:
    """Result of authorizing one action against the grant.

    ``allowed`` — may this already-policy-permitted action proceed without
    a fresh prompt? ``terminal`` — the grant is now spent (ceiling hit) or
    revoked, so the caller should stop and the next action must re-prompt.
    """

    allowed: bool
    reason: str
    terminal: bool = False


class GrantStore:
    """Reads/writes/locks the grant file and enforces the ceilings.

    One store points at one grant file. The backend uses it to ``issue``
    and ``revoke``; the MCP server uses it (a fresh instance, same path) to
    ``authorize_action`` under an exclusive lock so concurrent tool calls
    can't race the counters.
    """

    def __init__(self, path: Path, audit_log: AuditLog) -> None:
        self._path = path
        self._audit = audit_log

    # -- lifecycle ------------------------------------------------------

    def issue(self, *, workspace: str, root: Path, ceilings: GrantCeilings) -> SessionGrant:
        grant = SessionGrant(
            grant_id=uuid.uuid4().hex,
            workspace=workspace,
            root=str(root),
            ceilings=ceilings,
            issued_at=time.time(),
        )
        record = {
            **asdict(grant),
            "actions_used": 0,
            "tokens_used": 0,
            "revoked": False,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(record), encoding="utf-8")
        self._record("grant.issue", "allow", "success", workspace, f"grant {grant.grant_id} issued")
        return grant

    def revoke(self) -> None:
        """Mark the grant revoked. Takes effect before the next
        ``authorize_action`` (which checks the revoked flag first).
        """
        with self._locked() as record:
            if record is None:
                return
            if not record.get("revoked", False):
                record["revoked"] = True
                self._write(record)
                self._record(
                    "grant.revoke",
                    "denied",
                    "refused",
                    record.get("workspace", "-"),
                    "grant revoked by owner",
                )

    # -- enforcement ----------------------------------------------------

    def authorize_action(self, action: str, *, cost_tokens: int = 0) -> GrantDecision:
        """Authorize ONE already-permitted action against the grant, under
        an exclusive lock. Order (fail closed): revoked -> wall-clock ->
        action count -> token ceiling. On success, increments the counters
        and persists. This NEVER makes an allow decision about *what* the
        action is — that was decided by the absolute policy before this is
        called; here we only decide whether the grant still covers it.
        """
        with self._locked() as record:
            if record is None:
                return self._deny(action, "-", "no active session grant", terminal=True)

            workspace = str(record.get("workspace", "-"))

            if record.get("revoked", False):
                return self._deny(action, workspace, "session grant was revoked", terminal=True)

            issued_at = float(record.get("issued_at", 0.0))
            ceilings = record.get("ceilings", {})
            wall = float(ceilings.get("wall_clock_seconds", 0.0))
            if wall > 0 and (time.time() - issued_at) > wall:
                return self._deny(
                    action, workspace, "session grant expired (wall-clock)", terminal=True
                )

            actions_used = int(record.get("actions_used", 0))
            max_actions = int(ceilings.get("max_actions", 0))
            if max_actions > 0 and actions_used >= max_actions:
                return self._deny(
                    action, workspace, "session grant expired (action ceiling)", terminal=True
                )

            tokens_used = int(record.get("tokens_used", 0))
            max_tokens = int(ceilings.get("max_tokens", 0))
            if max_tokens > 0 and (tokens_used + cost_tokens) > max_tokens:
                return self._deny(
                    action, workspace, "session grant expired (token ceiling)", terminal=True
                )

            record["actions_used"] = actions_used + 1
            record["tokens_used"] = tokens_used + max(0, cost_tokens)
            self._write(record)
            self._record(
                "grant.use",
                "allow",
                "success",
                workspace,
                f"{action} (action {record['actions_used']}/{max_actions or '∞'})",
            )
            return GrantDecision(allowed=True, reason="within grant")

    def snapshot(self) -> dict[str, Any] | None:
        """Return the current on-disk record (for status/tests), or None."""
        if not self._path.exists():
            return None
        with contextlib.suppress(json.JSONDecodeError, OSError):
            data: Any = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        return None

    # -- internals ------------------------------------------------------

    def _deny(self, action: str, workspace: str, reason: str, *, terminal: bool) -> GrantDecision:
        self._record("grant.ceiling", "denied", "refused", workspace, f"{action}: {reason}")
        return GrantDecision(allowed=False, reason=reason, terminal=terminal)

    class _LockedRecord:
        """Context manager: opens the grant file, takes an exclusive lock,
        yields the parsed record (or None if absent/corrupt), and releases
        the lock on exit. Writes happen via ``GrantStore._write`` while the
        lock is held.
        """

        def __init__(self, path: Path) -> None:
            self._path = path
            self._handle: TextIO | None = None

        def __enter__(self) -> dict[str, Any] | None:
            if not self._path.exists():
                return None
            self._handle = self._path.open("r+", encoding="utf-8")
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
            try:
                data: Any = json.loads(self._handle.read() or "null")
            except json.JSONDecodeError:
                return None
            return data if isinstance(data, dict) else None

        def __exit__(self, *_exc: object) -> None:
            if self._handle is not None:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
                self._handle.close()
                self._handle = None

    def _locked(self) -> GrantStore._LockedRecord:
        return GrantStore._LockedRecord(self._path)

    def _write(self, record: dict[str, Any]) -> None:
        self._path.write_text(json.dumps(record), encoding="utf-8")

    def _record(
        self, operation: str, decision: str, outcome: str, workspace: str, reason: str
    ) -> None:
        self._audit.record(
            AuditEntry(
                tool=_GRANT_TOOL,
                operation=operation,
                decision=decision,  # type: ignore[arg-type]
                outcome=outcome,  # type: ignore[arg-type]
                target=f"[{workspace}]",
                reason=reason,
                duration_ms=0.0,
                permissions=("claude_code.session",),
            )
        )
