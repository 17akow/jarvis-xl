"""Data access for ``cowork_audit`` — the append-only autonomy record.

COWORK_ZONE.md §7.3 point 9: "Every autonomous outbound writes an
immutable audit row: prompt hash, model, provider, guardrail results,
policy decision, correlation ID, final text. Non-repudiation is required
to debug an incident after it happens."

**Append-only, made real rather than asserted.** §10 writes "append-only"
as a comment, which is a property no SQL schema can enforce. Two
mechanisms make it true here, the same two ``backend/security/audit.py``
uses for the file log — and reusing the technique inside the table §10
defines was the deliberate alternative to running two separate audit
stores:

  1. **By construction.** ``record()`` is the only write method. There is
     no update, no delete, no correction path. A wrong row is followed by
     another row, never edited.
  2. **By hash chain.** Each row stores a keyed hash of its own content
     and the hash of the row before it. Editing or deleting any row
     breaks every link after it, and ``verify_chain`` reports the first
     break. The key lives in the OS keychain and never enters a log line
     or a sandbox, so forging a re-verifying chain needs the key rather
     than the algorithm.

**Every decision is recorded, not only the sends.** A draft that was
never sent, a candidate the guardrails blocked, a message L0 declined to
write — all of them get a row. The trail exists to answer "why did
nothing happen", which is the harder question, and a log of only the
successes cannot answer it.

**The final text is stored.** §10's ``payload_ref`` implies somewhere to
reference and there is nowhere; §7.3 point 9 names "final text" outright.
It is stored in a table only the owner's own machine can read, and the
alternative — an audit trail that cannot show what was said — would not
be an audit trail.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend.managers.cowork.repositories._mapping import iso, now, require_dt
from backend.managers.database import DatabaseManager

GENESIS_HASH = "0" * 64
"""What the first row's ``prev_hash`` points at. A fixed sentinel rather
than an empty string, so "no previous row" and "the previous hash was
lost" cannot be confused."""

_COLUMNS = (
    "id, zone_id, actor_agent, action, autonomy_level, policy_json, guardrail_json, "
    "prompt_hash, model, provider, final_text, correlation_id, created_at, "
    "prev_hash, entry_hash"
)


class AuditAction:
    """The ``action`` values this phase writes.

    Strings rather than an enum because the audit table is meant to
    outlive the code that writes it: a row recorded under an action name
    a later version deletes should still read correctly, and an enum
    invites exactly that deletion.
    """

    DECISION = "autonomy.decision"
    DRAFTED = "draft.generated"
    BLOCKED = "candidate.blocked"
    DELIVERED = "draft.delivered"
    SENT = "message.sent"
    RECALLED = "message.recalled"
    SUPPRESSED = "reply.suppressed"


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """One row of ``cowork_audit``."""

    id: str
    zone_id: str
    actor_agent: str
    action: str
    correlation_id: str
    created_at: datetime
    prev_hash: str
    entry_hash: str
    autonomy_level: str | None = None
    policy: Mapping[str, Any] | None = None
    guardrails: Sequence[Mapping[str, Any]] = ()
    prompt_hash: str | None = None
    model: str | None = None
    provider: str | None = None
    final_text: str | None = None


@dataclass(frozen=True, slots=True)
class ChainResult:
    """Outcome of ``verify_chain``."""

    intact: bool
    records_checked: int
    broken_at: str | None = None
    detail: str = "chain intact"


def prompt_fingerprint(prompt: str) -> str:
    """§7.3 point 9's "prompt hash".

    A hash rather than the prompt itself: the prompt embeds the peer's
    message and the owner's context, and the audit question it answers is
    "was this the same prompt", not "what did it say". The final text is
    stored in full because that one *is* the thing under review.
    """
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _canonical(payload: Mapping[str, Any]) -> str:
    """Deterministic JSON, so a hash recomputed later matches byte for
    byte. Same serialization as ``backend/security/audit.py``."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _chain_hash(content: str, key: bytes | None) -> str:
    data = content.encode("utf-8")
    if key is not None:
        return hmac.new(key, data, hashlib.sha256).hexdigest()
    return hashlib.sha256(data).hexdigest()


def _to_record(row: Mapping[str, Any]) -> AuditRecord:
    return AuditRecord(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        actor_agent=str(row["actor_agent"]),
        action=str(row["action"]),
        correlation_id=str(row["correlation_id"]),
        created_at=require_dt(row["created_at"]),
        prev_hash=str(row["prev_hash"]),
        entry_hash=str(row["entry_hash"]),
        autonomy_level=None if row["autonomy_level"] is None else str(row["autonomy_level"]),
        policy=json.loads(str(row["policy_json"])),
        guardrails=json.loads(str(row["guardrail_json"])),
        prompt_hash=None if row["prompt_hash"] is None else str(row["prompt_hash"]),
        model=None if row["model"] is None else str(row["model"]),
        provider=None if row["provider"] is None else str(row["provider"]),
        final_text=None if row["final_text"] is None else str(row["final_text"]),
    )


class AuditRepository:
    """Appends and reads audit rows. There is no update and no delete."""

    def __init__(self, db: DatabaseManager, *, hmac_key: bytes | None = None) -> None:
        self._db = db
        self._hmac_key = hmac_key

    async def record(
        self,
        *,
        zone_id: str,
        actor_agent: str,
        action: str,
        correlation_id: str,
        autonomy_level: str | None = None,
        policy: Mapping[str, Any] | None = None,
        guardrails: Sequence[Mapping[str, Any]] = (),
        prompt_hash: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        final_text: str | None = None,
    ) -> AuditRecord:
        """Append one row, linked to the row before it.

        The read of the previous hash and the insert share one
        transaction. Without that, two concurrent decisions could both
        read the same ``prev_hash`` and produce a fork — two rows
        claiming the same parent, which verification would report as a
        break even though nothing was tampered with.
        """
        async with self._db.transaction() as tx:
            last = await tx.fetch_one(
                "SELECT entry_hash FROM cowork_audit WHERE zone_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (zone_id,),
            )
            prev_hash = GENESIS_HASH if last is None else str(last["entry_hash"])

            record_id = str(uuid.uuid4())
            stamp = now()
            content = {
                "id": record_id,
                "zone_id": zone_id,
                "actor_agent": actor_agent,
                "action": action,
                "autonomy_level": autonomy_level,
                "policy": dict(policy or {}),
                "guardrails": [dict(entry) for entry in guardrails],
                "prompt_hash": prompt_hash,
                "model": model,
                "provider": provider,
                "final_text": final_text,
                "correlation_id": correlation_id,
                "created_at": iso(stamp),
                "prev_hash": prev_hash,
            }
            entry_hash = _chain_hash(_canonical(content), self._hmac_key)

            await tx.execute(
                "INSERT INTO cowork_audit "
                "(id, zone_id, actor_agent, action, autonomy_level, policy_json, "
                " guardrail_json, prompt_hash, model, provider, final_text, "
                " correlation_id, created_at, prev_hash, entry_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record_id,
                    zone_id,
                    actor_agent,
                    action,
                    autonomy_level,
                    _canonical(dict(policy or {})),
                    _canonical({"checks": [dict(entry) for entry in guardrails]}),
                    prompt_hash,
                    model,
                    provider,
                    final_text,
                    correlation_id,
                    iso(stamp),
                    prev_hash,
                    entry_hash,
                ),
            )
            row = await tx.fetch_one(
                f"SELECT {_COLUMNS} FROM cowork_audit WHERE id = ?", (record_id,)
            )
            if row is None:  # pragma: no cover - insert then miss is impossible
                raise RuntimeError("audit insert did not persist")
            return _to_record(_normalize_row(row))

    async def list_for_zone(self, zone_id: str, *, limit: int = 100) -> tuple[AuditRecord, ...]:
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM cowork_audit WHERE zone_id = ? "
            "ORDER BY created_at ASC, id ASC LIMIT ?",
            (zone_id, limit),
        )
        return tuple(_to_record(_normalize_row(row)) for row in rows)

    async def list_since(
        self, zone_id: str, *, since: datetime, limit: int = 1000
    ) -> tuple[AuditRecord, ...]:
        """Rows in a window — what ``/digest`` counts."""
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM cowork_audit WHERE zone_id = ? AND created_at >= ? "
            "ORDER BY created_at ASC, id ASC LIMIT ?",
            (zone_id, iso(since), limit),
        )
        return tuple(_to_record(_normalize_row(row)) for row in rows)

    async def list_for_correlation(self, correlation_id: str) -> tuple[AuditRecord, ...]:
        """Every row on one chain — §13's traceability requirement, as a query."""
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM cowork_audit WHERE correlation_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (correlation_id,),
        )
        return tuple(_to_record(_normalize_row(row)) for row in rows)

    async def verify_chain(self, zone_id: str) -> ChainResult:
        """Recompute every row's hash and check every link.

        Reports the first break rather than a count of them: after the
        first edit every later link fails too, so a total would say
        "everything after line 40" in a less useful way.
        """
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM cowork_audit WHERE zone_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (zone_id,),
        )
        expected_prev = GENESIS_HASH
        for index, row in enumerate(rows):
            # The RAW row, deliberately: the hash was computed over the
            # stored envelope, so verification must read what was stored
            # rather than the reader-facing shape _normalize_row produces.
            if str(row["prev_hash"]) != expected_prev:
                return ChainResult(
                    intact=False,
                    records_checked=index,
                    broken_at=str(row["id"]),
                    detail="prev_hash does not match the previous row's entry_hash",
                )
            content = {
                "id": str(row["id"]),
                "zone_id": str(row["zone_id"]),
                "actor_agent": str(row["actor_agent"]),
                "action": str(row["action"]),
                "autonomy_level": row["autonomy_level"],
                "policy": json.loads(str(row["policy_json"])),
                "guardrails": json.loads(str(row["guardrail_json"]))["checks"],
                "prompt_hash": row["prompt_hash"],
                "model": row["model"],
                "provider": row["provider"],
                "final_text": row["final_text"],
                "correlation_id": str(row["correlation_id"]),
                "created_at": str(row["created_at"]),
                "prev_hash": str(row["prev_hash"]),
            }
            recomputed = _chain_hash(_canonical(content), self._hmac_key)
            if recomputed != str(row["entry_hash"]):
                return ChainResult(
                    intact=False,
                    records_checked=index,
                    broken_at=str(row["id"]),
                    detail="row content does not match its recorded hash",
                )
            expected_prev = str(row["entry_hash"])
        return ChainResult(intact=True, records_checked=len(rows))


def _normalize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Unwrap the guardrail envelope so readers see a plain list.

    Stored as ``{"checks": [...]}`` rather than a bare array because a
    JSON column holding a top-level array is awkward to extend — a later
    phase adding a summary field alongside the checks would otherwise
    need a migration.
    """
    normalized = dict(row)
    guardrails = json.loads(str(normalized["guardrail_json"]))
    normalized["guardrail_json"] = _canonical(guardrails.get("checks", []))
    return normalized
