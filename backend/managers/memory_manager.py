"""Memory Manager (Phase 3, extended Phase 3B) — the WRITE ARBITER for fact
memory, now writing (and reading) TWO stores.

MEMORY.md §2/§26: "the Memory Manager is the only component responsible for
memory operations." Agents and tools NEVER write memory directly
(AGENTS.md §14) — they call ``remember``/``recall`` here, and this manager
is the only code that writes the ``facts`` table OR the vector store.
Enforced structurally by ``tests/unit/test_write_arbiter.py`` (no other
module authors facts-table writes) and behaviourally (a fact without
provenance is rejected).

Four properties this manager guarantees:

  * **Provenance is mandatory (row one).** Every fact carries where it came
    from, who asserted it, when, a confidence score, and the raw supporting
    text (MEMORY.md §3 "Importance Driven"). A write missing any of these is
    rejected here — and the schema's NOT NULL columns reject it again at the
    storage layer. This is the thing that cannot be retrofitted, so it is
    required from the first write.

  * **Conflicts never lose data.** A new value for an existing subject does
    NOT overwrite: the old fact is marked non-current (superseded_by/at) and
    retained, the new one becomes current — atomically, in one SQLite
    transaction. "Latest wins by default, old retained and auditable" (never
    destroyed). The old fact's VECTOR is flipped ``is_current=False`` too
    (best-effort — see the two-store consistency model below) so it stops
    surfacing as current via semantic search.

  * **Two-store consistency, honestly partial.** SQLite is the single source
    of truth (Phase 3); the vector store is an INDEX into it, never a second
    copy of the truth (DATABASE.md §14: "Qdrant never stores original
    documents"). ``remember()`` writes SQLite FIRST, inside its own
    transaction, and only then attempts to embed + upsert the vector,
    best-effort. If that second step fails for any reason (embedding model
    error, vector store unavailable), the fact is NOT lost and NOT rolled
    back — it simply stays ``embedded=0`` (structurally recallable, not yet
    semantically searchable) and ``reembed_pending()`` — run once, best-
    effort, at ``initialize()``, and callable on demand — backfills it
    later. No orphan vectors: a point is only ever upserted after its fact
    row already exists and committed.

  * **No secret ever lands in memory OR in the embedding model.** value and
    supporting_text are passed through the existing registered-secret
    redaction before storage AND before being sent to the embedding model —
    a registered secret can never reach the vector store even indirectly via
    an embedding of it (MEMORY.md §3 "Privacy First").
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from backend.core.interfaces import (
    FactRecord,
    IManager,
    IMemory,
    IVectorStore,
    Provenance,
)
from backend.core.logging import redact_secrets
from backend.managers.database import DatabaseManager
from backend.security.audit import AuditEntry, AuditLog

logger = logging.getLogger(__name__)

# The Memory Manager's OWN collection in the shared vector store (Phase 4:
# VectorStore now hosts multiple named collections — "knowledge" is the
# Knowledge Manager's sibling collection in the SAME store/model, never a
# second embedder or engine instance).
_COLLECTION = "memory"

# Minimum cosine similarity for a semantic hit to broaden a recall (Task 2).
# Without a floor, a small collection with no genuinely relevant candidate
# would still return whatever's left just to fill `limit` — a real gap found
# while testing this phase (see _recall_semantic). Calibrated against
# BAAI/bge-small-en-v1.5 (backend/managers/vector_store.py's chosen model):
# same-meaning/different-wording pairs scored 0.78-0.87 in testing;
# unrelated pairs scored 0.40-0.52. 0.55 sits with margin on both sides.
_MIN_SEMANTIC_SIMILARITY = 0.55


class MemoryError(Exception):
    """Base for memory-arbiter refusals (kept out of the storage layer)."""


class MemoryProvenanceError(MemoryError):
    """A fact was submitted without complete provenance. Non-negotiable: a
    fact cannot exist without knowing where it came from and who asserted it.
    """


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_subject(subject: str) -> str:
    """The conflict key: whitespace-collapsed, lowercased. So "My Address"
    and "my  address" are recognized as the same subject when detecting a
    contradiction. The value keeps its original text.
    """
    return " ".join(subject.split()).lower()


class MemoryManager(IMemory, IManager):
    """Owns fact memory. The only writer of the ``facts`` table AND the only
    caller of the vector store.

    Both an ``IMemory`` (the write-arbiter contract callers depend on) and an
    ``IManager`` (so ``ServiceRegistry.start_all()/stop_all()`` drive its
    lifecycle, initializing it AFTER the Database Manager AND the Vector
    Store it depends on).
    """

    def __init__(
        self, database: DatabaseManager, vector_store: IVectorStore, audit_log: AuditLog
    ) -> None:
        self._db = database
        self._vectors = vector_store
        self._audit = audit_log

    # ------------------------------------------------------------------
    # IManager lifecycle (registered as an IManager in bootstrap)
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        # The Database Manager (initialized first) owns the schema; nothing
        # to open here. A real query confirms the facts table is reachable.
        await self._db.fetch_one("SELECT COUNT(*) AS n FROM facts")
        # Phase 4: the vector store hosts multiple collections now; this
        # manager owns and ensures its own ("memory").
        await self._vectors.ensure_collection(_COLLECTION)
        # Best-effort backfill of any fact whose embedding write failed on a
        # prior run (Task 3's consistency model: never lose the fact, always
        # recoverable). Never allowed to fail startup itself.
        try:
            backfilled = await self.reembed_pending()
            if backfilled:
                logger.info(
                    "backfilled pending embeddings",
                    extra={"event": "MemoryBackfill", "count": backfilled},
                )
        except Exception:  # noqa: BLE001 - startup must never fail on this
            logger.exception(
                "embedding backfill failed at startup; will retry on next call",
                extra={"event": "MemoryBackfillFailed"},
            )

    async def shutdown(self) -> None:
        return None

    async def health(self) -> dict[str, Any]:
        try:
            row = await self._db.fetch_one("SELECT COUNT(*) AS n FROM facts WHERE is_current = 1")
            pending = await self._db.fetch_one("SELECT COUNT(*) AS n FROM facts WHERE embedded = 0")
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return {"status": "unhealthy", "error": str(exc)}
        vector_health = await self._vectors.collection_health(_COLLECTION)
        return {
            "status": "healthy",
            "current_facts": int(row["n"]) if row else 0,
            "pending_embeddings": int(pending["n"]) if pending else 0,
            "vector_store": vector_health,
        }

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        row = await self._db.fetch_one("SELECT COUNT(*) AS n FROM facts")
        return {"total_facts": int(row["n"]) if row else 0}

    # ------------------------------------------------------------------
    # Write arbiter
    # ------------------------------------------------------------------

    async def remember(
        self,
        *,
        subject: str,
        value: str,
        provenance: Provenance,
        confidence: float = 0.8,
    ) -> FactRecord:
        started = time.monotonic()
        self._require_provenance(subject, value, provenance)

        # Privacy First: never let a registered secret land in memory.
        safe_value = redact_secrets(value)
        safe_support = redact_secrets(provenance.supporting_text)
        norm_subject = _normalize_subject(subject)

        current = await self._current_fact(norm_subject)

        if current is not None and current.value == safe_value:
            # Same subject, same value — a reaffirmation, not a conflict.
            # Nothing lost, nothing duplicated.
            return current

        new_id = str(uuid.uuid4())
        now = _now()
        async with self._db.transaction() as tx:
            # Insert the new current fact FIRST, so the old fact's
            # superseded_by FK (-> facts.id) has a target to point at. Both
            # statements are in one transaction, so the pair is atomic — a
            # conflict never leaves the old row orphaned or the new one lost.
            await tx.execute(
                "INSERT INTO facts (id, subject, value, confidence, source_type, source_ref, "
                "created_by, supporting_text, is_current, superseded_by, superseded_at, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, ?, ?)",
                (
                    new_id,
                    norm_subject,
                    safe_value,
                    confidence,
                    provenance.source_type,
                    provenance.source_ref,
                    provenance.created_by,
                    safe_support,
                    now,
                    now,
                ),
            )
            if current is not None:
                # Conflict: retain the old fact, mark it superseded. NEVER
                # deleted or overwritten — both rows survive, auditable.
                await tx.execute(
                    "UPDATE facts SET is_current = 0, superseded_by = ?, superseded_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (new_id, now, now, current.id),
                )

        operation = "supersede" if current is not None else "remember"
        self._audit_write(operation, norm_subject, provenance, started, superseded=current)
        logger.info(
            "fact stored",
            extra={
                "event": "FactStored",
                "operation": operation,
                "subject": norm_subject,
                "created_by": provenance.created_by,
            },
        )

        # Vector store write: best-effort, AFTER the SQLite commit above. If
        # this fails, the fact already exists and is already structurally
        # recallable — it just stays embedded=0 until reembed_pending()
        # backfills it (Task 3's consistency model; never lose the fact).
        await self._embed_and_index(new_id, norm_subject, safe_value, safe_support, provenance)
        if current is not None and current.embedded:
            # The superseded fact's vector must stop surfacing as current —
            # flip its payload without touching the vector itself (cheap,
            # and it stays searchable under include_superseded=True).
            await self._safe_set_payload(current.id, {"is_current": False})

        stored = await self._fact_by_id(new_id)
        assert stored is not None  # just inserted in the committed transaction
        return stored

    async def recall(
        self,
        *,
        subject: str | None = None,
        query: str | None = None,
        source_ref: str | None = None,
        limit: int = 20,
        include_superseded: bool = False,
    ) -> list[FactRecord]:
        structured = await self._recall_structured(
            subject=subject,
            query=query,
            source_ref=source_ref,
            limit=limit,
            include_superseded=include_superseded,
        )
        if query is None or len(structured) >= limit:
            # No free-text query to broaden with, or structured match alone
            # already filled the request — semantic search only ever ADDS
            # results a keyword match would have missed, never replaces them.
            return structured[:limit]

        semantic = await self._recall_semantic(
            query=query,
            subject=subject,
            source_ref=source_ref,
            limit=limit,
            include_superseded=include_superseded,
            exclude_ids={fact.id for fact in structured},
        )
        return (structured + semantic)[:limit]

    async def reembed_pending(self) -> int:
        """Backfill any fact whose embedding write previously failed
        (``embedded = 0``). Called once, best-effort, at ``initialize()``;
        also callable directly (e.g. an on-demand reconcile, or a test
        proving recovery from a simulated failure). Returns the count
        successfully backfilled.
        """
        rows = await self._db.fetch_all("SELECT * FROM facts WHERE embedded = 0")
        backfilled = 0
        for row in rows:
            fact = _row_to_fact(row)
            ok = await self._embed_and_index(
                fact.id,
                fact.subject,
                fact.value,
                fact.provenance.supporting_text,
                fact.provenance,
                is_current=fact.is_current,
            )
            if ok:
                backfilled += 1
        return backfilled

    # ------------------------------------------------------------------
    # internals — structured + semantic recall
    # ------------------------------------------------------------------

    async def _recall_structured(
        self,
        *,
        subject: str | None,
        query: str | None,
        source_ref: str | None,
        limit: int,
        include_superseded: bool,
    ) -> list[FactRecord]:
        clauses: list[str] = []
        params: list[str | int] = []
        if not include_superseded:
            clauses.append("is_current = 1")
        if subject is not None:
            clauses.append("subject = ?")
            params.append(_normalize_subject(subject))
        if source_ref is not None:
            clauses.append("source_ref = ?")
            params.append(source_ref)
        if query is not None:
            like = f"%{query.lower()}%"
            clauses.append(
                "(LOWER(subject) LIKE ? OR LOWER(value) LIKE ? OR LOWER(supporting_text) LIKE ?)"
            )
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = await self._db.fetch_all(
            f"SELECT * FROM facts {where} ORDER BY rowid DESC LIMIT ?", params
        )
        return [_row_to_fact(row) for row in rows]

    async def _recall_semantic(
        self,
        *,
        query: str,
        subject: str | None,
        source_ref: str | None,
        limit: int,
        include_superseded: bool,
        exclude_ids: set[str],
    ) -> list[FactRecord]:
        """Broaden a recall with embedding-similarity matches. Defense in
        depth against stale-resurrection (a superseded fact must NEVER
        surface as current): the vector search itself filters on the
        ``is_current`` payload flag, AND every hit is re-resolved against
        the AUTHORITATIVE SQLite row (never trusting the vector payload as
        truth — DATABASE.md §14) and re-checked there too. Never raises —
        MEMORY.md §28 "the inability to retrieve memory should never crash
        the application"; a vector-store failure just yields no semantic
        broadening, structured results still return.
        """
        try:
            safe_query = redact_secrets(query)
            [query_vector] = await self._vectors.embed([safe_query])
            must_match: dict[str, Any] = {}
            if not include_superseded:
                must_match["is_current"] = True
            if subject is not None:
                must_match["subject"] = _normalize_subject(subject)
            if source_ref is not None:
                must_match["source_ref"] = source_ref
            hits = await self._vectors.search(
                _COLLECTION, query_vector, limit=limit + len(exclude_ids), must_match=must_match
            )
        except Exception:  # noqa: BLE001 - semantic broadening is best-effort
            logger.exception(
                "semantic recall failed; returning structured results only",
                extra={"event": "SemanticRecallFailed"},
            )
            return []

        resolved: list[FactRecord] = []
        seen = set(exclude_ids)
        for hit in hits:
            if hit.score < _MIN_SEMANTIC_SIMILARITY:
                # Without a floor, "broadening" degenerates into "return
                # whatever's in the collection" once a small collection runs
                # out of genuinely relevant candidates (found live writing
                # this phase's own tests: an unrelated fact was returned
                # purely because there was room left under `limit`).
                # Empirically calibrated against BAAI/bge-small-en-v1.5:
                # same-meaning/different-wording pairs scored 0.78-0.87;
                # unrelated pairs scored 0.40-0.52 — 0.55 sits cleanly
                # between them with margin on both sides.
                continue
            if hit.point_id in seen:
                continue
            seen.add(hit.point_id)
            # Re-fetch from SQLite — the vector payload is only an index,
            # never trusted as the fact's authoritative current state.
            fact = await self._fact_by_id(hit.point_id)
            if fact is None:
                continue
            if not include_superseded and not fact.is_current:
                continue  # stale vector payload; SQLite is truth, skip it
            resolved.append(fact)
            if len(resolved) >= limit:
                break
        return resolved

    async def _embed_and_index(
        self,
        fact_id: str,
        subject: str,
        value: str,
        supporting_text: str,
        provenance: Provenance,
        *,
        is_current: bool = True,
    ) -> bool:
        """Best-effort: embed the fact's text and upsert its vector, then
        mark it ``embedded=1``. Returns whether it succeeded; NEVER raises —
        a failure here must not lose or roll back an already-stored fact.

        ``is_current`` defaults True (a freshly ``remember()``-ed fact is
        always current at the moment it's created). ``reembed_pending()``
        passes the fact's ACTUAL current SQLite status — a fact can already
        be superseded by the time its backfill runs (embedding failed, then
        later got superseded before the backfill caught up), and its vector
        payload must reflect that from the moment it's first written, not
        default to True and rely on a later supersede to fix it.
        """
        text = f"{subject}: {value}. {supporting_text}"
        try:
            [vector] = await self._vectors.embed([text])
            await self._vectors.upsert(
                _COLLECTION,
                fact_id,
                vector,
                {
                    "subject": subject,
                    "source_ref": provenance.source_ref,
                    "is_current": is_current,
                },
            )
            await self._db.execute("UPDATE facts SET embedded = 1 WHERE id = ?", (fact_id,))
            return True
        except Exception:  # noqa: BLE001 - two-store consistency is best-effort
            logger.exception(
                "embedding write failed; fact remains stored and structurally "
                "recallable, will be backfilled by reembed_pending()",
                extra={"event": "EmbeddingWriteFailed", "fact_id": fact_id},
            )
            return False

    async def _safe_set_payload(self, point_id: str, payload: dict[str, Any]) -> None:
        try:
            await self._vectors.set_payload(_COLLECTION, point_id, payload)
        except Exception:  # noqa: BLE001 - best-effort; SQLite is still truth
            logger.exception(
                "failed to update superseded fact's vector payload",
                extra={"event": "VectorPayloadUpdateFailed", "point_id": point_id},
            )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _require_provenance(self, subject: str, value: str, provenance: Provenance) -> None:
        if not subject.strip():
            raise MemoryProvenanceError("A fact must have a non-empty subject.")
        if not value.strip():
            raise MemoryProvenanceError("A fact must have a non-empty value.")
        missing = [
            field
            for field, val in (
                ("source_type", provenance.source_type),
                ("source_ref", provenance.source_ref),
                ("created_by", provenance.created_by),
                ("supporting_text", provenance.supporting_text),
            )
            if not str(val).strip()
        ]
        if missing:
            raise MemoryProvenanceError(
                f"A fact cannot be stored without provenance; missing: {missing}."
            )

    async def _current_fact(self, norm_subject: str) -> FactRecord | None:
        row = await self._db.fetch_one(
            "SELECT * FROM facts WHERE subject = ? AND is_current = 1 ORDER BY rowid DESC LIMIT 1",
            (norm_subject,),
        )
        return _row_to_fact(row) if row is not None else None

    async def _fact_by_id(self, fact_id: str) -> FactRecord | None:
        row = await self._db.fetch_one("SELECT * FROM facts WHERE id = ?", (fact_id,))
        return _row_to_fact(row) if row is not None else None

    def _audit_write(
        self,
        operation: str,
        subject: str,
        provenance: Provenance,
        started: float,
        *,
        superseded: FactRecord | None,
    ) -> None:
        reason = (
            f"source={provenance.source_type}:{provenance.source_ref} by={provenance.created_by}"
        )
        if superseded is not None:
            reason += f" superseded={superseded.id}"
        self._audit.record(
            AuditEntry(
                tool="memory",
                operation=operation,
                decision="allow",
                outcome="success",
                target=subject,
                reason=reason,
                duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                permissions=("memory.write",),
                component="MemoryManager",
            )
        )


def _row_to_fact(row: dict[str, Any]) -> FactRecord:
    return FactRecord(
        id=str(row["id"]),
        subject=str(row["subject"]),
        value=str(row["value"]),
        confidence=float(row["confidence"]),
        provenance=Provenance(
            source_type=row["source_type"],
            source_ref=str(row["source_ref"]),
            created_by=str(row["created_by"]),
            supporting_text=str(row["supporting_text"]),
        ),
        is_current=bool(row["is_current"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        superseded_by=str(row["superseded_by"]) if row["superseded_by"] is not None else None,
        superseded_at=str(row["superseded_at"]) if row["superseded_at"] is not None else None,
        embedded=bool(row.get("embedded", 0)),
    )
