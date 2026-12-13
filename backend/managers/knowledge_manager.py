"""Knowledge Manager (Phase 4) — the WRITE ARBITER + retrieval path for
authoritative reference content from an Obsidian vault.

KNOWLEDGE_SYSTEM.md §1: "Unlike Memory, Knowledge represents authoritative
information that can be referenced repeatedly without depending on previous
conversations." This is a DIFFERENT manager, a DIFFERENT vector collection
(``"knowledge"``, never ``"memory"``), and a DIFFERENT lifecycle from the
Memory Manager — knowledge is never routed through it, and a vault document
is never stored as a "fact." (KNOWLEDGE_SYSTEM.md §14/§27: "All access
passes through the Knowledge Manager"; enforced structurally by
``tests/unit/test_knowledge_write_arbiter.py``, mirroring Phase 3's
write-arbiter test for facts.)

Four properties this manager guarantees:

  * **Source attribution is mandatory (row one).** Every chunk traces back
    to its document (FK, NOT NULL), path, and section — the schema itself
    forbids a chunk without it, the same "impossible to retrofit" discipline
    Phase 3 built for fact provenance.

  * **The vault is the source of truth; SQLite is bookkeeping + the
    authoritative chunk TEXT; the vector store is only an index.**
    (KNOWLEDGE_PIPELINE.md §11.) A chunk's TEXT lives in
    ``knowledge_chunks.text`` — never duplicated into the vector payload
    (DATABASE.md §14 "Qdrant never stores original documents"). Every
    retrieval re-resolves a vector hit against this authoritative row; the
    vector payload is only ever a filterable pointer.

  * **Re-indexing never leaves a stale chunk retrievable.** Editing a
    document deletes ALL its old chunk rows (and their vector points)
    BEFORE inserting the new ones, atomically in one SQLite transaction —
    so a re-index can never produce a moment where both old and new chunks
    coexist as "current." Deleting a vault file removes its chunks the same
    way. A vector-delete that fails leaves a harmless orphan point: since
    retrieval ALWAYS re-resolves against the authoritative SQLite row
    (never trusts the vector payload), an orphan whose SQL row is gone can
    never resurface as content — it just occupies a little disk space until
    a future successful delete. (Reported as a known, low-priority residual
    rather than built out further — no reconcile-orphans job this phase.)

  * **Vault reads are governed, never a bypass.** Every discovered file
    path is resolved and checked through the SAME
    ``backend.security.blocklist.PathValidator`` the filesystem tools use,
    scoped to the registered vault's root — a credential file or a
    symlink-escape is refused exactly as it would be for a human ``/tool``
    read. Secret redaction applies to a document's full text before
    chunking/embedding, same guarantee as fact memory.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from backend.core.interfaces import (
    IKnowledge,
    IManager,
    IndexResult,
    IVectorStore,
    KnowledgeChunk,
    NoteWriteMode,
    NoteWriteResult,
)
from backend.core.logging import redact_secrets
from backend.knowledge.chunker import chunk_document, clean_markdown, parse_frontmatter
from backend.managers.database import DatabaseManager
from backend.security.audit import AuditDecision, AuditEntry, AuditLog
from backend.security.blocklist import PathNotAllowedError, PathValidator
from backend.security.vaults import (
    EXCLUDED_FOLDERS,
    UnknownVaultError,
    is_excluded,
    resolve_vault,
)

logger = logging.getLogger(__name__)

# Knowledge's own collection in the shared vector store — a sibling of
# Memory's "memory" collection in the SAME engine/model (see
# backend/managers/vector_store.py's module docstring).
_COLLECTION = "knowledge"

# Same empirical basis as Memory's _MIN_SEMANTIC_SIMILARITY (Phase 3B): a
# floor so a small knowledge base doesn't return an irrelevant chunk just to
# fill `limit`. Same model, same embedding space — no reason to recalibrate.
_MIN_SIMILARITY = 0.55

#: ``[[target]]``, ``[[target|alias]]``, ``[[target#heading]]`` — the
#: link syntax Obsidian writes and ``clean_markdown`` leaves alone.
_WIKILINK_TARGET_RE = re.compile(r"\[\[([^\]]+)\]\]")


class KnowledgeError(Exception):
    """Base for knowledge-arbiter refusals."""


class KnowledgeSourceError(KnowledgeError):
    """A chunk was about to be stored without a traceable source. Should be
    unreachable in practice (every code path here supplies it) — a defensive
    invariant check, the same role ``MemoryProvenanceError`` plays.
    """


def _now() -> str:
    return datetime.now(UTC).isoformat()


class KnowledgeManager(IKnowledge, IManager):
    """Owns knowledge ingestion + retrieval. The only writer of the
    ``knowledge_documents``/``knowledge_chunks`` tables AND the only caller
    of the vector store's ``"knowledge"`` collection.
    """

    def __init__(
        self, database: DatabaseManager, vector_store: IVectorStore, audit_log: AuditLog
    ) -> None:
        self._db = database
        self._vectors = vector_store
        self._audit = audit_log

    # ------------------------------------------------------------------
    # IManager lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        await self._db.fetch_one("SELECT COUNT(*) AS n FROM knowledge_documents")
        await self._vectors.ensure_collection(_COLLECTION)
        try:
            backfilled = await self.reembed_pending()
            if backfilled:
                logger.info(
                    "backfilled pending knowledge embeddings",
                    extra={"event": "KnowledgeBackfill", "count": backfilled},
                )
        except Exception:  # noqa: BLE001 - startup must never fail on this
            logger.exception(
                "knowledge embedding backfill failed at startup; will retry on next call",
                extra={"event": "KnowledgeBackfillFailed"},
            )

    async def shutdown(self) -> None:
        return None

    async def health(self) -> dict[str, Any]:
        try:
            docs = await self._db.fetch_one("SELECT COUNT(*) AS n FROM knowledge_documents")
            chunks = await self._db.fetch_one("SELECT COUNT(*) AS n FROM knowledge_chunks")
            pending = await self._db.fetch_one(
                "SELECT COUNT(*) AS n FROM knowledge_chunks WHERE embedded = 0"
            )
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return {"status": "unhealthy", "error": str(exc)}
        vector_health = await self._vectors.collection_health(_COLLECTION)
        return {
            "status": "healthy",
            "documents": int(docs["n"]) if docs else 0,
            "chunks": int(chunks["n"]) if chunks else 0,
            "pending_embeddings": int(pending["n"]) if pending else 0,
            "vector_store": vector_health,
        }

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        docs = await self._db.fetch_one("SELECT COUNT(*) AS n FROM knowledge_documents")
        return {"total_documents": int(docs["n"]) if docs else 0}

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    async def index_vault(self, vault_name: str) -> IndexResult:
        vault_root = self._resolve_vault(vault_name)
        validator = PathValidator(allowed_roots=(vault_root,), base_dir=vault_root)

        discovered: dict[str, Path] = {}
        for path in sorted(vault_root.rglob("*.md")):
            rel = path.relative_to(vault_root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            # Folders the owner has declared off-limits — see
            # backend/security/vaults.py. Skipped at DISCOVERY, so an
            # excluded note is never read, never chunked, never embedded,
            # and can never surface through automatic context retrieval.
            if is_excluded(str(rel)):
                continue
            discovered[str(rel)] = path

        scanned = 0
        indexed = 0
        unchanged = 0
        chunks_written = 0

        for doc_path, abs_path in discovered.items():
            scanned += 1
            try:
                resolved = validator.resolve_and_check(str(abs_path))
            except PathNotAllowedError as exc:
                logger.warning(
                    "skipping a vault file blocked by governance",
                    extra={
                        "event": "KnowledgeReadBlocked",
                        "doc_path": doc_path,
                        "reason": exc.reason,
                    },
                )
                continue
            outcome, written = await self._index_one(vault_name, vault_root, doc_path, resolved)
            if outcome == "unchanged":
                unchanged += 1
            else:
                indexed += 1
                chunks_written += written

        deleted = await self._delete_missing_documents(vault_name, set(discovered))

        result = IndexResult(
            vault_name=vault_name,
            documents_scanned=scanned,
            documents_indexed=indexed,
            documents_unchanged=unchanged,
            documents_deleted=deleted,
            chunks_written=chunks_written,
        )
        self._audit_index(vault_name, result)
        return result

    async def index_document(self, vault_name: str, doc_path: str) -> IndexResult:
        vault_root = self._resolve_vault(vault_name)
        # The same exclusion the sweep applies. Without it, naming an
        # excluded file explicitly would index the one thing the folder
        # exists to keep out — a door beside the wall.
        if is_excluded(doc_path):
            raise KnowledgeError(
                f"{doc_path!r} is inside a folder JARVIS does not index "
                f"({sorted(EXCLUDED_FOLDERS)})."
            )
        validator = PathValidator(allowed_roots=(vault_root,), base_dir=vault_root)
        try:
            resolved = validator.resolve_and_check(str(vault_root / doc_path))
        except PathNotAllowedError as exc:
            raise KnowledgeError(f"{doc_path!r}: {exc.reason}") from exc

        outcome, written = await self._index_one(vault_name, vault_root, doc_path, resolved)
        result = IndexResult(
            vault_name=vault_name,
            documents_scanned=1,
            documents_indexed=0 if outcome == "unchanged" else 1,
            documents_unchanged=1 if outcome == "unchanged" else 0,
            documents_deleted=0,
            chunks_written=written,
        )
        self._audit_index(vault_name, result, doc_path=doc_path)
        return result

    async def linked_chunks(
        self, vault_name: str, doc_path: str, *, limit: int = 4
    ) -> list[KnowledgeChunk]:
        """The notes this note points at — see ``IKnowledge.linked_chunks``.

        Best-effort throughout: a missing file, an unresolvable link or a
        note that is not indexed all just yield fewer neighbours. Enrichment
        must never be the reason a turn fails.
        """
        try:
            vault_root = self._resolve_vault(vault_name)
        except KnowledgeError:
            return []

        targets = self._links_in(vault_root, doc_path)
        if not targets:
            return []

        known = await self._resolve_link_targets(vault_name, targets)
        chunks: list[KnowledgeChunk] = []
        for path in known:
            if len(chunks) >= limit:
                break
            row = await self._db.fetch_one(
                "SELECT kc.id, kc.chunk_index, kc.section, kc.text, kd.vault_name, kd.doc_path "
                "FROM knowledge_chunks kc JOIN knowledge_documents kd ON kc.document_id = kd.id "
                "WHERE kd.vault_name = ? AND kd.doc_path = ? ORDER BY kc.chunk_index LIMIT 1",
                (vault_name, path),
            )
            if row is None:
                continue
            chunks.append(
                KnowledgeChunk(
                    id=str(row["id"]),
                    vault_name=str(row["vault_name"]),
                    doc_path=str(row["doc_path"]),
                    section=row["section"],
                    chunk_index=int(row["chunk_index"]),
                    text=str(row["text"]),
                    # No similarity to report: this note was reached because
                    # another note points at it, not because it resembled
                    # the question. Inventing a score here would let a
                    # structural neighbour outrank a real semantic hit.
                    score=None,
                )
            )
        return chunks

    def _links_in(self, vault_root: Path, doc_path: str) -> list[str]:
        """Wikilink targets written in a note, in the order they appear.

        Read through the same PathValidator the rest of the read path uses:
        a link is a string from a file, and following one must not become a
        way to read outside the vault.
        """
        validator = PathValidator(allowed_roots=(vault_root,), base_dir=vault_root)
        try:
            resolved = validator.resolve_and_check(str(vault_root / doc_path))
            raw = resolved.read_text(encoding="utf-8")
        except (PathNotAllowedError, OSError, UnicodeDecodeError):
            return []

        targets: list[str] = []
        for match in _WIKILINK_TARGET_RE.findall(raw):
            # "[[path/Note|alias]]" and "[[Note#heading]]" both name the
            # same note as "[[path/Note]]" — strip what is not the target.
            target = match.split("|", 1)[0].split("#", 1)[0].strip()
            if target and target not in targets:
                targets.append(target)
        return targets

    async def _resolve_link_targets(self, vault_name: str, targets: list[str]) -> list[str]:
        """Turn link text into indexed document paths, preserving order.

        Obsidian lets a link name a full path (``[[05-Career/Freelancer]]``)
        or just a title (``[[Freelancer]]``), so both are resolved: exact
        path first, then a unique basename match. A basename that matches
        several notes is skipped rather than guessed — picking one would be
        arbitrary, and the wrong note is worse than no note.
        """
        rows = await self._db.fetch_all(
            "SELECT doc_path FROM knowledge_documents WHERE vault_name = ?", (vault_name,)
        )
        by_path = {str(r["doc_path"]).removesuffix(".md"): str(r["doc_path"]) for r in rows}
        by_stem: dict[str, list[str]] = {}
        for stem, path in by_path.items():
            by_stem.setdefault(stem.rsplit("/", 1)[-1], []).append(path)

        resolved: list[str] = []
        for target in targets:
            key = target.removesuffix(".md")
            if is_excluded(key + ".md"):
                continue  # never follow a link into a folder we do not read
            match = by_path.get(key)
            if match is None:
                candidates = by_stem.get(key.rsplit("/", 1)[-1], [])
                match = candidates[0] if len(candidates) == 1 else None
            if match is not None and match not in resolved:
                resolved.append(match)
        return resolved

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def write_note(
        self,
        vault_name: str,
        doc_path: str,
        content: str,
        *,
        mode: NoteWriteMode = NoteWriteMode.CREATE,
    ) -> NoteWriteResult:
        """Write a note into the vault and index it in the same call.

        **Write then index, never write alone.** The vault is the source of
        truth and SQLite plus the vector store are its index; a note written
        without indexing is a fact the assistant owns and cannot find, which
        is worse than not having written it — the owner is told it was saved
        and then it does not come back in search. Indexing is therefore part
        of the write, not a follow-up the caller is trusted to remember.

        **The index failing does not un-write the note.** If embedding is
        down, the file is still on disk and Obsidian still shows it; the
        chunks land with ``embedded = 0`` and ``reembed_pending()`` picks
        them up later, which is the same degradation the read path already
        has. The result says how many chunks made it, so the caller can tell
        "saved and searchable" from "saved".
        """
        vault_root = self._resolve_vault(vault_name)
        # Audited from here on, refusals included: a rejected write is an
        # attempt to put content somewhere it was not allowed, which is the
        # entry an audit log exists for. The shape check used to raise
        # before any of this and left no trace at all — so a "../" attempt,
        # the most interesting case there is, was the one that went
        # unrecorded.
        try:
            relative = self._check_note_path(doc_path)
        except KnowledgeError as exc:
            self._audit_write(vault_name, doc_path, mode, decision="denied", reason=str(exc))
            raise

        validator = PathValidator(allowed_roots=(vault_root,), base_dir=vault_root)
        try:
            resolved = validator.resolve_and_check(str(vault_root / relative))
        except PathNotAllowedError as exc:
            self._audit_write(vault_name, relative, mode, decision="denied", reason=exc.reason)
            raise KnowledgeError(f"{doc_path!r}: {exc.reason}") from exc

        existed = resolved.exists()
        if existed and mode is NoteWriteMode.CREATE:
            self._audit_write(
                vault_name, relative, mode, decision="denied", reason="note already exists"
            )
            raise KnowledgeError(
                f"{relative!r} already exists in vault {vault_name!r}. "
                f"Use mode='append' to add to it, or mode='overwrite' to replace it."
            )
        if existed and not resolved.is_file():
            self._audit_write(
                vault_name, relative, mode, decision="denied", reason="target is not a file"
            )
            raise KnowledgeError(f"{relative!r} exists in vault {vault_name!r} but is not a file.")

        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            written = self._write_bytes(resolved, content, mode)
        except OSError as exc:
            self._audit_write(vault_name, relative, mode, decision="allow", reason=f"failed: {exc}")
            raise KnowledgeError(f"Could not write {relative!r}: {exc}") from exc

        # Index the file as it now stands on disk — re-reading rather than
        # indexing `content` directly, because in append mode the document
        # is the whole file, not the fragment just added.
        _, chunks = await self._index_one(vault_name, vault_root, relative, resolved)

        result = NoteWriteResult(
            vault_name=vault_name,
            doc_path=relative,
            mode=mode,
            created=not existed,
            bytes_written=written,
            chunks_indexed=chunks,
        )
        self._audit_write(
            vault_name,
            relative,
            mode,
            decision="allow",
            reason=f"created={result.created} bytes={written} chunks={chunks}",
        )
        logger.info(
            "note written to vault",
            extra={
                "event": "KnowledgeNoteWritten",
                "vault": vault_name,
                "doc_path": relative,
                "mode": mode.value,
                # NOT "created": that is a reserved LogRecord attribute (the
                # record's own timestamp) and logging raises KeyError rather
                # than shadowing it. It cost a real bug: the note was written
                # and audited, then this line threw, so the tool reported
                # "Failed to save the note" for a note sitting on disk. Unit
                # tests missed it because pytest leaves logging at WARNING,
                # where logger.info() returns before building a record —
                # tests/unit/test_logging_extra_keys.py closes that gap.
                "note_created": result.created,
                "chunks_indexed": chunks,
            },
        )
        return result

    @staticmethod
    def _write_bytes(resolved: Path, content: str, mode: NoteWriteMode) -> int:
        """Put ``content`` on disk and report how many bytes it added.

        Append separates with a blank line when the existing note does not
        already end in one — markdown treats a missing blank line as a
        paragraph continuation, so appending without it silently glues the
        new entry onto the end of the last sentence.
        """
        if mode is NoteWriteMode.APPEND and resolved.exists():
            existing = resolved.read_text(encoding="utf-8")
            separator = "" if existing.endswith("\n\n") or not existing else (
                "\n" if existing.endswith("\n") else "\n\n"
            )
            payload = f"{separator}{content}"
            with resolved.open("a", encoding="utf-8") as handle:
                handle.write(payload)
            return len(payload.encode("utf-8"))
        resolved.write_text(content, encoding="utf-8")
        return len(content.encode("utf-8"))

    @staticmethod
    def _check_note_path(doc_path: str) -> str:
        """Normalise a vault-relative note path, or refuse it.

        Refuses absolutes and ``..`` here rather than leaving it all to the
        PathValidator. The validator is the real boundary and still runs;
        this exists so the common mistakes come back as an explanation the
        model can act on ("must be relative", "must end in .md") instead of
        a governance refusal, and so a path is never joined to the vault
        root before it is known to be relative.
        """
        candidate = doc_path.strip()
        if not candidate:
            raise KnowledgeError("A note path is required.")
        pure = PurePosixPath(candidate)
        if pure.is_absolute() or candidate.startswith("~"):
            raise KnowledgeError(
                f"{doc_path!r} must be relative to the vault root, not an absolute path."
            )
        if any(part == ".." for part in pure.parts):
            raise KnowledgeError(f"{doc_path!r} must not contain '..'.")
        if pure.suffix.lower() != ".md":
            raise KnowledgeError(
                f"{doc_path!r} must end in '.md' — a vault holds markdown notes."
            )
        if any(part.startswith(".") for part in pure.parts):
            # .obsidian/ and friends: the read path already skips dot-parts,
            # so writing into one would create a note that can never be
            # indexed or found.
            raise KnowledgeError(
                f"{doc_path!r} must not contain hidden path segments — the indexer skips them."
            )
        if is_excluded(str(pure)):
            # The owner keeps this folder to themselves. Refusing the WRITE
            # as well as the read is what makes it a boundary rather than a
            # filter: otherwise JARVIS could copy something sensitive out of
            # a conversation into the one place nobody is watching, and
            # nothing would ever index it to reveal that it had.
            raise KnowledgeError(
                f"{doc_path!r} is inside a folder JARVIS does not touch "
                f"({sorted(EXCLUDED_FOLDERS)}). Save it somewhere else, or put it "
                f"there yourself in Obsidian."
            )
        return str(pure)

    async def reembed_pending(self) -> int:
        """Backfill any chunk whose embedding write previously failed
        (``embedded = 0``) — the knowledge analogue of
        ``MemoryManager.reembed_pending``.
        """
        rows = await self._db.fetch_all(
            "SELECT kc.id, kc.text, kc.section, kd.vault_name, kd.doc_path, kc.document_id "
            "FROM knowledge_chunks kc JOIN knowledge_documents kd ON kc.document_id = kd.id "
            "WHERE kc.embedded = 0"
        )
        backfilled = 0
        for row in rows:
            ok = await self._embed_and_index(
                chunk_id=str(row["id"]),
                document_id=str(row["document_id"]),
                vault_name=str(row["vault_name"]),
                doc_path=str(row["doc_path"]),
                section=row["section"],
                text=str(row["text"]),
            )
            if ok:
                backfilled += 1
        return backfilled

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    async def search(
        self, query: str, *, vault_name: str | None = None, limit: int = 5
    ) -> list[KnowledgeChunk]:
        try:
            safe_query = redact_secrets(query)
            [vector] = await self._vectors.embed([safe_query])
            must_match: dict[str, Any] = {}
            if vault_name is not None:
                must_match["vault_name"] = vault_name
            hits = await self._vectors.search(
                _COLLECTION, vector, limit=limit * 2, must_match=must_match
            )
        except Exception:  # noqa: BLE001 - retrieval failures degrade, never crash
            logger.exception("knowledge search failed", extra={"event": "KnowledgeSearchFailed"})
            return []

        results: list[KnowledgeChunk] = []
        for hit in hits:
            if hit.score < _MIN_SIMILARITY:
                continue
            row = await self._db.fetch_one(
                "SELECT kc.id, kc.chunk_index, kc.section, kc.text, kd.vault_name, kd.doc_path "
                "FROM knowledge_chunks kc JOIN knowledge_documents kd ON kc.document_id = kd.id "
                "WHERE kc.id = ?",
                (hit.point_id,),
            )
            if row is None:
                continue  # deleted since embedding, or a harmless delete-failure orphan
            results.append(
                KnowledgeChunk(
                    id=str(row["id"]),
                    vault_name=str(row["vault_name"]),
                    doc_path=str(row["doc_path"]),
                    section=row["section"],
                    chunk_index=int(row["chunk_index"]),
                    text=str(row["text"]),
                    score=hit.score,
                )
            )
            if len(results) >= limit:
                break
        return results

    # ------------------------------------------------------------------
    # internals — per-document indexing
    # ------------------------------------------------------------------

    def _resolve_vault(self, vault_name: str) -> Path:
        """A vault name -> its root, from the VAULT registry.

        Not the workspace registry, which it used to use: that one also
        feeds ``allowed_roots()`` to the terminal tool, so resolving vaults
        through it meant every registered vault was also somewhere JARVIS
        could run shell commands. See ``backend/security/vaults.py``.
        """
        try:
            return resolve_vault(vault_name)
        except UnknownVaultError as exc:
            raise KnowledgeError(str(exc)) from exc

    async def _index_one(
        self, vault_name: str, vault_root: Path, doc_path: str, resolved_path: Path
    ) -> tuple[str, int]:
        """Index (or re-index) one document. Returns ``("unchanged", 0)`` or
        ``("indexed", chunks_written)``.
        """
        if not resolved_path.is_file():
            return "unchanged", 0  # a directory matched by governance quirk; nothing to index

        try:
            raw_text = resolved_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            logger.warning(
                "skipping an unreadable vault file",
                extra={"event": "KnowledgeReadFailed", "doc_path": doc_path},
            )
            return "unchanged", 0

        mtime = resolved_path.stat().st_mtime
        content_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()

        existing = await self._db.fetch_one(
            "SELECT id, content_hash, mtime FROM knowledge_documents "
            "WHERE vault_name = ? AND doc_path = ?",
            (vault_name, doc_path),
        )
        if existing is not None:
            if float(existing["mtime"]) == mtime:
                return "unchanged", 0  # fast path: mtime untouched, skip re-reading logic entirely
            if str(existing["content_hash"]) == content_hash:
                # Touched but not actually changed — refresh mtime only, no re-embed.
                await self._db.execute(
                    "UPDATE knowledge_documents SET mtime = ?, updated_at = ? WHERE id = ?",
                    (mtime, _now(), existing["id"]),
                )
                return "unchanged", 0

        _, body = parse_frontmatter(raw_text)
        cleaned = redact_secrets(clean_markdown(body))
        chunks = chunk_document(cleaned)

        now = _now()
        document_id = str(existing["id"]) if existing is not None else str(uuid.uuid4())
        old_chunk_ids: list[str] = []
        if existing is not None:
            old_rows = await self._db.fetch_all(
                "SELECT id FROM knowledge_chunks WHERE document_id = ?", (document_id,)
            )
            old_chunk_ids = [str(r["id"]) for r in old_rows]

        new_chunk_rows: list[tuple[str, int, str | None, str]] = []
        async with self._db.transaction() as tx:
            if existing is not None:
                # Delete ALL old chunk rows BEFORE inserting new ones, in the
                # SAME transaction — a re-index can never leave old and new
                # chunks coexisting as "current" (the stale-chunk seam).
                await tx.execute(
                    "DELETE FROM knowledge_chunks WHERE document_id = ?", (document_id,)
                )
                await tx.execute(
                    "UPDATE knowledge_documents SET content_hash = ?, mtime = ?, updated_at = ? "
                    "WHERE id = ?",
                    (content_hash, mtime, now, document_id),
                )
            else:
                await tx.execute(
                    "INSERT INTO knowledge_documents "
                    "(id, vault_name, doc_path, content_hash, mtime, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (document_id, vault_name, doc_path, content_hash, mtime, now, now),
                )
            for chunk in chunks:
                chunk_id = str(uuid.uuid4())
                if not document_id:
                    raise KnowledgeSourceError("a chunk cannot be stored without its document id")
                await tx.execute(
                    "INSERT INTO knowledge_chunks "
                    "(id, document_id, chunk_index, section, text, embedded, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, ?)",
                    (chunk_id, document_id, chunk.index, chunk.section, chunk.text, now),
                )
                new_chunk_rows.append((chunk_id, chunk.index, chunk.section, chunk.text))

        # Vector side: best-effort, AFTER the SQLite commit (Task 3's
        # consistency model — never lose/roll back the chunk on a failure
        # here). Old points are deleted best-effort; a failure here leaves a
        # harmless orphan (see module docstring).
        if old_chunk_ids:
            await self._safe_delete(old_chunk_ids)
        for chunk_id, _chunk_index, section, text in new_chunk_rows:
            await self._embed_and_index(
                chunk_id=chunk_id,
                document_id=document_id,
                vault_name=vault_name,
                doc_path=doc_path,
                section=section,
                text=text,
            )
        return "indexed", len(new_chunk_rows)

    async def _delete_missing_documents(self, vault_name: str, discovered_paths: set[str]) -> int:
        rows = await self._db.fetch_all(
            "SELECT id, doc_path FROM knowledge_documents WHERE vault_name = ?", (vault_name,)
        )
        deleted = 0
        for row in rows:
            doc_path = str(row["doc_path"])
            if doc_path in discovered_paths:
                continue
            document_id = str(row["id"])
            chunk_rows = await self._db.fetch_all(
                "SELECT id FROM knowledge_chunks WHERE document_id = ?", (document_id,)
            )
            point_ids = [str(r["id"]) for r in chunk_rows]
            async with self._db.transaction() as tx:
                await tx.execute(
                    "DELETE FROM knowledge_chunks WHERE document_id = ?", (document_id,)
                )
                await tx.execute("DELETE FROM knowledge_documents WHERE id = ?", (document_id,))
            if point_ids:
                await self._safe_delete(point_ids)
            deleted += 1
            logger.info(
                "removed a deleted vault document's chunks",
                extra={
                    "event": "KnowledgeDocumentDeleted",
                    "vault_name": vault_name,
                    "doc_path": doc_path,
                },
            )
        return deleted

    async def _embed_and_index(
        self,
        *,
        chunk_id: str,
        document_id: str,
        vault_name: str,
        doc_path: str,
        section: str | None,
        text: str,
    ) -> bool:
        embed_text = f"{section}: {text}" if section else text
        try:
            [vector] = await self._vectors.embed([embed_text])
            await self._vectors.upsert(
                _COLLECTION,
                chunk_id,
                vector,
                {"document_id": document_id, "vault_name": vault_name, "doc_path": doc_path},
            )
            await self._db.execute(
                "UPDATE knowledge_chunks SET embedded = 1 WHERE id = ?", (chunk_id,)
            )
            return True
        except Exception:  # noqa: BLE001 - two-store consistency is best-effort
            logger.exception(
                "knowledge embedding write failed; chunk remains stored and structurally "
                "recallable, will be backfilled by reembed_pending()",
                extra={"event": "KnowledgeEmbeddingWriteFailed", "chunk_id": chunk_id},
            )
            return False

    async def _safe_delete(self, point_ids: list[str]) -> None:
        try:
            await self._vectors.delete(_COLLECTION, point_ids)
        except Exception:  # noqa: BLE001 - best-effort; SQL is already truth
            logger.exception(
                "failed to delete stale knowledge vectors; harmless orphan(s) left "
                "(never surface — retrieval re-resolves against SQL)",
                extra={"event": "KnowledgeVectorDeleteFailed", "count": len(point_ids)},
            )

    def _audit_index(
        self, vault_name: str, result: IndexResult, *, doc_path: str | None = None
    ) -> None:
        started = time.monotonic()
        self._audit.record(
            AuditEntry(
                tool="knowledge",
                operation="index_document" if doc_path else "index_vault",
                decision="allow",
                outcome="success",
                target=doc_path or vault_name,
                reason=(
                    f"scanned={result.documents_scanned} indexed={result.documents_indexed} "
                    f"unchanged={result.documents_unchanged} deleted={result.documents_deleted} "
                    f"chunks={result.chunks_written}"
                ),
                duration_ms=round((time.monotonic() - started) * 1000.0, 3),
                permissions=("knowledge.write",),
                component="KnowledgeManager",
            )
        )

    def _audit_write(
        self,
        vault_name: str,
        doc_path: str,
        mode: NoteWriteMode,
        *,
        decision: AuditDecision,
        reason: str,
    ) -> None:
        """Record every note write, INCLUDING the refused ones.

        A refusal is the more interesting record of the two: it is the
        trace of something asking to put content somewhere it was not
        allowed to, which is exactly what an audit log is for.
        """
        self._audit.record(
            AuditEntry(
                tool="knowledge",
                operation=f"write_note.{mode.value}",
                decision=decision,
                outcome="success" if decision == "allow" else "refused",
                target=f"{vault_name}/{doc_path}",
                reason=reason,
                duration_ms=0.0,
                permissions=("knowledge.write",),
                component="KnowledgeManager",
            )
        )
