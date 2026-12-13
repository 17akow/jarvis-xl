"""Data access for ``guardrail_events`` (COWORK_ZONE.md §10, §13).

**Why this exists alongside ``cowork_audit.guardrail_json``.** The audit
row carries the same checks as a blob, and one store would have been
simpler. They answer different questions, and only one of them is a
query:

  * The audit blob answers "what happened to *this* message" — you have a
    correlation id and you want the whole decision.
  * This table answers "how often does *this guard* fire" — §13's
    metrics name "guardrail blocks by guardrail", and a spike in that
    number is the alert §13 asks for. Extracting it from JSON blobs
    across every audit row is not a query anybody will run twice.

So the blob stays the record and this stays the index. They are written
from the same outcome in the same pass, which is what keeps them from
disagreeing.

Nothing here updates or deletes. A check happened; a later check is a
later row.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend.core.interfaces import Severity
from backend.managers.cowork.repositories._mapping import iso, now, require_dt
from backend.managers.database import DatabaseManager

_COLUMNS = (
    "id, zone_id, subject_type, subject_id, guardrail, severity, passed, "
    "reason, created_at"
)


@dataclass(frozen=True, slots=True)
class GuardrailEventRecord:
    """One recorded check."""

    id: str
    zone_id: str
    subject_type: str
    subject_id: str
    guardrail: str
    severity: Severity
    passed: bool
    reason: str
    created_at: datetime


def _to_record(row: Mapping[str, Any]) -> GuardrailEventRecord:
    return GuardrailEventRecord(
        id=str(row["id"]),
        zone_id=str(row["zone_id"]),
        subject_type=str(row["subject_type"]),
        subject_id=str(row["subject_id"]),
        guardrail=str(row["guardrail"]),
        severity=Severity(row["severity"]),
        passed=bool(row["passed"]),
        reason=str(row["reason"]),
        created_at=require_dt(row["created_at"]),
    )


class GuardrailEventRepository:
    """Appends and reads guardrail check records."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def record_many(
        self,
        *,
        zone_id: str,
        subject_type: str,
        subject_id: str,
        checks: Sequence[Mapping[str, Any]],
    ) -> int:
        """Append every check from one pipeline pass.

        Passing checks included. Recording only failures would make a
        guard that was disabled indistinguishable from one that was
        satisfied — and "did that guard even run" is the first question
        after something got through.
        """
        if not checks:
            return 0
        stamp = iso(now())
        async with self._db.transaction() as tx:
            for check in checks:
                await tx.execute(
                    "INSERT INTO guardrail_events "
                    "(id, zone_id, subject_type, subject_id, guardrail, severity, "
                    " passed, reason, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        zone_id,
                        subject_type,
                        subject_id,
                        str(check.get("guardrail", "")),
                        str(check.get("severity", "")),
                        1 if check.get("passed") else 0,
                        str(check.get("reason", "")),
                        stamp,
                    ),
                )
        return len(checks)

    async def list_for_subject(
        self, subject_type: str, subject_id: str
    ) -> tuple[GuardrailEventRecord, ...]:
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM guardrail_events "
            "WHERE subject_type = ? AND subject_id = ? ORDER BY created_at ASC, id ASC",
            (subject_type, subject_id),
        )
        return tuple(_to_record(row) for row in rows)

    async def count_failures_by_guardrail(
        self, zone_id: str, *, since: datetime | None = None
    ) -> dict[str, int]:
        """§13's "guardrail blocks by guardrail", as one query.

        The reason this table exists rather than being derived from the
        audit blob.
        """
        if since is None:
            rows = await self._db.fetch_all(
                "SELECT guardrail, COUNT(*) AS n FROM guardrail_events "
                "WHERE zone_id = ? AND passed = 0 GROUP BY guardrail",
                (zone_id,),
            )
        else:
            rows = await self._db.fetch_all(
                "SELECT guardrail, COUNT(*) AS n FROM guardrail_events "
                "WHERE zone_id = ? AND passed = 0 AND created_at >= ? GROUP BY guardrail",
                (zone_id, iso(since)),
            )
        return {str(row["guardrail"]): int(row["n"]) for row in rows}
