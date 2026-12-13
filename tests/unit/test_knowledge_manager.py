"""Knowledge Manager (Phase 4): mandatory source attribution, incremental
indexing (unchanged/edited/deleted), collection separation from Memory,
secret redaction before embedding, two-store consistency, and governed
vault reads. Runs against a real Database Manager + SQLite and a hermetic
``FakeVectorStore`` — mirrors ``tests/unit/test_memory_manager.py``.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.knowledge_harness import KnowledgeStack, open_stack, write_note
from tests.fixtures.vector_store_fake import FakeVectorStore

from backend.core.interfaces import NoteWriteMode
from backend.core.logging import register_secret
from backend.managers.knowledge_manager import KnowledgeError, KnowledgeManager


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[KnowledgeStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setattr(
        "backend.security.vaults.VAULT_REGISTRY", {"vault": root}, raising=True
    )
    return root


def _kb(stack: KnowledgeStack) -> KnowledgeManager:
    return stack.knowledge


def _vectors(stack: KnowledgeStack) -> FakeVectorStore:
    assert isinstance(stack.vectors, FakeVectorStore)
    return stack.vectors


class TestSourceAttributionIsMandatory:
    async def test_a_search_hit_always_carries_its_source(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "deploy.md", "# Deploy\nRelease script runs every Friday")
        await _kb(stack).index_vault("vault")

        hits = await _kb(stack).search("release script Friday")
        assert hits
        assert hits[0].vault_name == "vault"
        assert hits[0].doc_path == "deploy.md"
        assert hits[0].section == "Deploy"

    async def test_a_chunk_row_without_a_document_id_is_rejected_by_the_schema(
        self, stack: KnowledgeStack
    ) -> None:
        """The schema itself forbids a chunk without a traceable source
        (NOT NULL FK) — the same "impossible to retrofit" discipline as
        fact provenance. A direct attempt to insert an orphan chunk must
        fail at the database layer, not merely by convention.
        """
        with pytest.raises(sqlite3.IntegrityError):
            await stack.db.execute(
                "INSERT INTO knowledge_chunks "
                "(id, document_id, chunk_index, section, text, embedded, created_at) "
                "VALUES ('orphan', NULL, 0, NULL, 'no source', 0, '2026-01-01')"
            )


class TestIncrementalIndexing:
    async def test_indexing_an_unchanged_vault_reembeds_nothing(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# A\nSome content about apples.")
        first = await _kb(stack).index_vault("vault")
        assert first.documents_indexed == 1

        _vectors(stack).embed_calls.clear()
        second = await _kb(stack).index_vault("vault")
        assert second.documents_indexed == 0
        assert second.documents_unchanged == 1
        assert second.chunks_written == 0
        assert _vectors(stack).embed_calls == []

    async def test_a_touched_but_unmodified_file_is_not_reembedded(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """mtime changed but content_hash didn't — the two-tier check's
        authoritative fallback must still recognize "unchanged".
        """
        path = write_note(vault, "a.md", "# A\nSame content.")
        await _kb(stack).index_vault("vault")

        # Touch: bump mtime without changing content.
        os.utime(path, None)
        _vectors(stack).embed_calls.clear()
        result = await _kb(stack).index_vault("vault")
        assert result.documents_unchanged == 1
        assert result.documents_indexed == 0
        assert _vectors(stack).embed_calls == []

    async def test_editing_a_document_replaces_its_chunks_with_no_stale_survivor(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# Mission\nThe launch codename for this mission is Nightingale")
        await _kb(stack).index_vault("vault")
        old_hits = await _kb(stack).search("mission codename Nightingale")
        assert old_hits

        write_note(vault, "a.md", "# Mission\nThe launch codename for this mission is Falcon")
        result = await _kb(stack).index_vault("vault")
        assert result.documents_indexed == 1

        stale = await _kb(stack).search("mission codename Nightingale")
        assert stale == [], "the old content must not be retrievable after an edit"
        fresh = await _kb(stack).search("mission codename Falcon")
        assert any("Falcon" in h.text for h in fresh)

    async def test_deleting_a_document_removes_its_chunks(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        path = write_note(vault, "a.md", "# Recipe\nSauce ingredient is basil")
        await _kb(stack).index_vault("vault")
        assert await _kb(stack).search("sauce basil ingredient")

        path.unlink()
        result = await _kb(stack).index_vault("vault")
        assert result.documents_deleted == 1

        assert await _kb(stack).search("sauce basil ingredient") == []

    async def test_index_document_indexes_exactly_one_file(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# A\nAlpha exclusive zestful keyword")
        write_note(vault, "b.md", "# B\nBeta separate wordlist item")
        result = await _kb(stack).index_document("vault", "a.md")
        assert result.documents_indexed == 1

        alpha = await _kb(stack).search("Alpha exclusive zestful")
        beta = await _kb(stack).search("Beta separate wordlist")
        assert alpha
        assert beta == [], "index_document must not touch other files in the vault"


class TestCollectionSeparation:
    async def test_knowledge_chunks_live_in_the_knowledge_collection(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# A\nContent about oranges.")
        await _kb(stack).index_vault("vault")
        assert _vectors(stack).point_count("knowledge") > 0
        assert _vectors(stack).point_count("memory") == 0
        assert "knowledge" in _vectors(stack).ensured_collections
        assert "memory" not in _vectors(stack).ensured_collections

    async def test_knowledge_search_never_returns_a_memory_fact_and_vice_versa(
        self, stack: KnowledgeStack, vault: Path, tmp_path: Path
    ) -> None:
        from tests.fixtures.memory_harness import provenance

        from backend.managers.memory_manager import MemoryManager
        from backend.security.audit import AuditLog

        memory = MemoryManager(stack.db, stack.vectors, AuditLog(tmp_path / "mem_audit.log"))
        await memory.initialize()

        # Deliberately overlapping wording between a fact and a knowledge note.
        await memory.remember(subject="deployment day", value="Friday", provenance=provenance())
        write_note(vault, "a.md", "# Deployment\nDeployment happens Friday")
        await _kb(stack).index_vault("vault")

        knowledge_hits = await _kb(stack).search("deployment Friday")
        assert knowledge_hits, "the chunk must be findable at all for this to be a real proof"
        # KnowledgeChunk, never a FactRecord.
        assert all(not hasattr(h, "value") for h in knowledge_hits)
        assert all(h.vault_name == "vault" for h in knowledge_hits)

        memory_hits = await memory.recall(query="deployment day")
        assert memory_hits, "the fact must be findable at all for this to be a real proof"
        # FactRecord, never a KnowledgeChunk.
        assert all(not hasattr(h, "vault_name") for h in memory_hits)


class TestSecretRedaction:
    async def test_a_registered_secret_never_reaches_storage_or_embedding(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        register_secret("sk-TESTSECRET-abc")
        write_note(vault, "a.md", "# Creds\nthe api key is sk-TESTSECRET-abc for staging.")
        await _kb(stack).index_vault("vault")

        row = await stack.db.fetch_one("SELECT text FROM knowledge_chunks LIMIT 1")
        assert row is not None
        assert "sk-TESTSECRET-abc" not in row["text"]

        all_embedded_text = " ".join(text for call in _vectors(stack).embed_calls for text in call)
        assert "sk-TESTSECRET-abc" not in all_embedded_text
        assert "sk-TESTSECRET-abc" not in stack.audit_path.read_text()


class TestTwoStoreConsistency:
    async def test_an_embedding_failure_leaves_the_chunk_stored_and_unembedded(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        _vectors(stack).raise_on_upsert = RuntimeError("vector store unavailable")
        write_note(vault, "a.md", "# A\nContent about grapes.")
        await _kb(stack).index_vault("vault")

        row = await stack.db.fetch_one(
            "SELECT embedded FROM knowledge_chunks WHERE text LIKE '%grapes%'"
        )
        assert row is not None
        assert row["embedded"] == 0
        assert _vectors(stack).point_count("knowledge") == 0

    async def test_reembed_pending_backfills_a_previously_failed_write(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        _vectors(stack).raise_on_upsert = RuntimeError("transient")
        write_note(vault, "a.md", "# A\nContent about mangoes.")
        await _kb(stack).index_vault("vault")
        assert _vectors(stack).point_count("knowledge") == 0

        _vectors(stack).raise_on_upsert = None
        backfilled = await _kb(stack).reembed_pending()
        assert backfilled == 1
        assert _vectors(stack).point_count("knowledge") == 1


class TestRestartDurability:
    async def test_a_fresh_manager_over_the_same_db_and_engine_finds_the_same_chunks(
        self, tmp_path: Path, vault: Path
    ) -> None:
        """A "restart" reuses the SAME on-disk vector engine (embedded
        Qdrant persists to disk) — unlike the failure-then-backfill scenario
        below, nothing here was left unembedded, so a fresh manager must
        find the chunk without any backfill.
        """
        stack = await open_stack(tmp_path)
        try:
            write_note(vault, "a.md", "# Notes\nThis document explains content about telescopes")
            await stack.knowledge.index_vault("vault")
        finally:
            await stack.close()

        from backend.managers.database import DatabaseManager
        from backend.security.audit import AuditLog

        db2 = DatabaseManager(stack.db_path)
        await db2.initialize()
        try:
            knowledge2 = KnowledgeManager(db2, stack.vectors, AuditLog(stack.audit_path))
            await knowledge2.initialize()
            hits = await knowledge2.search("document explains telescopes")
            assert hits and hits[0].doc_path == "a.md"
        finally:
            await db2.shutdown()

    async def test_initialize_backfills_pending_embeddings_at_startup(
        self, tmp_path: Path, vault: Path
    ) -> None:
        """The knowledge analogue of
        ``test_memory_manager.py``'s ``test_initialize_backfills_pending_embeddings_at_startup``:
        an embedding write that failed during the original session is
        recovered automatically the next time a manager initializes over
        the same SQL truth, once the vector engine is healthy again.
        """
        failing_vectors = FakeVectorStore(raise_on_upsert=RuntimeError("down at write time"))
        stack = await open_stack(tmp_path, vector_store=failing_vectors)
        try:
            write_note(vault, "a.md", "# Notes\nThis document explains content about telescopes")
            await stack.knowledge.index_vault("vault")
            row = await stack.db.fetch_one("SELECT embedded FROM knowledge_chunks LIMIT 1")
            assert row is not None
            assert row["embedded"] == 0
        finally:
            await stack.close()

        healthy_vectors = FakeVectorStore()
        from backend.managers.database import DatabaseManager
        from backend.security.audit import AuditLog

        db2 = DatabaseManager(stack.db_path)
        await db2.initialize()
        try:
            knowledge2 = KnowledgeManager(db2, healthy_vectors, AuditLog(stack.audit_path))
            await knowledge2.initialize()
            hits = await knowledge2.search("document explains telescopes")
            assert hits and hits[0].doc_path == "a.md"
        finally:
            await db2.shutdown()


class TestHealthAndUnknownVault:
    async def test_health_reports_real_counts_and_vector_collection_health(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "a.md", "# A\nContent about kites.")
        await _kb(stack).index_vault("vault")

        health = await _kb(stack).health()
        assert health["status"] == "healthy"
        assert health["documents"] == 1
        assert health["chunks"] >= 1
        assert health["vector_store"]["collection"] == "knowledge"

    async def test_indexing_an_unregistered_vault_is_refused(self, stack: KnowledgeStack) -> None:
        with pytest.raises(KnowledgeError):
            await _kb(stack).index_vault("no-such-vault")


class TestWritingNotesIntoTheVault:
    """``write_note`` — the path that makes the vault a place Jarvis KEEPS
    things, not just one it reads.

    The property that matters most is the last one: a note is indexed by
    the same call that writes it, so "saved" and "findable" cannot come
    apart. Everything else here is the governance around that.
    """

    async def test_a_new_note_is_written_and_immediately_searchable(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        result = await _kb(stack).write_note(
            "vault", "Projects/roadmap.md", "# Roadmap\nShip the Telegram bot in autumn."
        )

        assert result.created is True
        assert result.chunks_indexed >= 1
        assert (vault / "Projects" / "roadmap.md").read_text(encoding="utf-8").startswith(
            "# Roadmap"
        )
        # The point of indexing inside the write: no second call needed.
        hits = await _kb(stack).search("ship the telegram bot")
        assert hits and hits[0].doc_path == "Projects/roadmap.md"

    async def test_missing_folders_are_created(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        await _kb(stack).write_note("vault", "a/b/c/deep.md", "# Deep\nNested note.")
        assert (vault / "a" / "b" / "c" / "deep.md").is_file()

    async def test_create_refuses_to_clobber_an_existing_note(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "notes.md", "# Notes\nSomething the owner wrote by hand.")

        with pytest.raises(KnowledgeError, match="already exists"):
            await _kb(stack).write_note("vault", "notes.md", "# Replaced\nGone.")

        assert "by hand" in (vault / "notes.md").read_text(encoding="utf-8")

    async def test_append_keeps_what_was_there(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "log.md", "# Log\nFirst entry.")

        result = await _kb(stack).write_note(
            "vault", "log.md", "Second entry.", mode=NoteWriteMode.APPEND
        )

        text = (vault / "log.md").read_text(encoding="utf-8")
        assert "First entry." in text
        assert "Second entry." in text
        assert result.created is False

    async def test_append_separates_entries_so_markdown_does_not_run_them_together(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Without a blank line markdown treats the new entry as a
        continuation of the previous paragraph — the log reads as one
        run-on sentence."""
        write_note(vault, "log.md", "First entry.")
        await _kb(stack).write_note("vault", "log.md", "Second entry.", mode=NoteWriteMode.APPEND)

        assert "First entry.\n\nSecond entry." in (vault / "log.md").read_text(encoding="utf-8")

    async def test_append_creates_the_note_when_it_is_missing(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """A running log should not need an existence check before the
        first entry."""
        result = await _kb(stack).write_note(
            "vault", "new-log.md", "# Log\nFirst.", mode=NoteWriteMode.APPEND
        )
        assert result.created is True
        assert (vault / "new-log.md").is_file()

    async def test_overwrite_replaces_the_whole_note(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "draft.md", "# Draft\nOld text.")

        await _kb(stack).write_note(
            "vault", "draft.md", "# Draft\nNew text.", mode=NoteWriteMode.OVERWRITE
        )

        text = (vault / "draft.md").read_text(encoding="utf-8")
        assert "New text." in text
        assert "Old text." not in text

    async def test_reindex_drops_the_old_content_from_search(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """An overwrite that left the old chunks searchable would answer
        from text no longer in the vault.

        Queries here repeat the note's own wording because the hermetic
        vector store is a bag-of-words fake, not a semantic model — a
        loosely-worded query scores below the similarity floor and the test
        would fail for a reason that has nothing to do with re-indexing.
        """
        await _kb(stack).write_note(
            "vault", "fact.md", "# Fact\nThe quarterly meeting is on Tuesday."
        )
        assert await _kb(stack).search("The quarterly meeting is on Tuesday")

        await _kb(stack).write_note(
            "vault",
            "fact.md",
            "# Fact\nThe quarterly meeting moved to Friday.",
            mode=NoteWriteMode.OVERWRITE,
        )

        hits = await _kb(stack).search("The quarterly meeting is on Tuesday")
        assert hits, "the replacement should still be findable"
        assert all("Tuesday" not in h.text for h in hits), "a stale chunk survived the overwrite"

    @pytest.mark.parametrize(
        "bad_path",
        [
            "../outside.md",
            "/etc/passwd.md",
            "~/secrets.md",
            "notes/../../escape.md",
            ".obsidian/config.md",
            "notes/.hidden/x.md",
            "plain.txt",
            "no-extension",
            "   ",
        ],
    )
    async def test_paths_that_escape_or_confuse_the_indexer_are_refused(
        self, stack: KnowledgeStack, vault: Path, bad_path: str
    ) -> None:
        with pytest.raises(KnowledgeError):
            await _kb(stack).write_note("vault", bad_path, "content")

    async def test_nothing_is_written_outside_the_vault(
        self, stack: KnowledgeStack, vault: Path, tmp_path: Path
    ) -> None:
        """The refusal above must be a refusal, not a redirect."""
        with pytest.raises(KnowledgeError):
            await _kb(stack).write_note("vault", "../escaped.md", "should never exist")
        assert not (tmp_path / "escaped.md").exists()

    async def test_an_unregistered_vault_is_refused(self, stack: KnowledgeStack) -> None:
        with pytest.raises(KnowledgeError, match="Unknown vault"):
            await _kb(stack).write_note("no-such-vault", "a.md", "content")

    async def test_a_refused_write_is_audited(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """The refusals are the entries worth having: something asked to
        put content somewhere it was not allowed to."""
        from backend.security.audit import read_recent_entries

        with pytest.raises(KnowledgeError):
            await _kb(stack).write_note("vault", "../escaped.md", "content")

        entries = read_recent_entries(stack.audit_path, limit=10)
        refusals = [e for e in entries if e.get("outcome") == "refused"]
        assert refusals, "a refused vault write left no audit trail"
        assert refusals[0]["tool"] == "knowledge"


class TestFoldersJarvisMustNotTouch:
    """``Private/`` — somewhere in the owner's own vault that automatic
    retrieval cannot reach.

    The motivating case is concrete: the owner's profile contains a passport
    number, a home address and a phone number. Everything indexed is
    reachable by context retrieval, which can put it in a prompt and from
    there into a spoken reply. This is the boundary that stops that.
    """

    async def test_an_excluded_note_is_never_indexed(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "Private/identity.md", "# Identity\nPassport AE 4142768.")
        write_note(vault, "Profile/about.md", "# About\nAlex builds things.")

        result = await _kb(stack).index_vault("vault")

        assert result.documents_scanned == 1, "the private note should never be scanned"
        assert result.documents_indexed == 1

    async def test_an_excluded_note_can_never_be_found_by_search(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """The assertion that matters: not merely unindexed, unreachable."""
        write_note(vault, "Private/identity.md", "# Identity\nPassport number AE 4142768 issued.")
        await _kb(stack).index_vault("vault")

        hits = await _kb(stack).search("Passport number AE 4142768 issued")

        assert hits == []

    async def test_the_exclusion_is_case_insensitive(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """A folder typed 'private' in Obsidian must be as safe as 'Private'."""
        write_note(vault, "private/secret.md", "# Secret\nDo not index this line.")
        result = await _kb(stack).index_vault("vault")
        assert result.documents_scanned == 0

    async def test_naming_an_excluded_file_directly_does_not_index_it(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """A door beside the wall: the sweep skips the folder, so indexing
        one file by name must be refused too."""
        write_note(vault, "Private/identity.md", "# Identity\nPassport.")
        with pytest.raises(KnowledgeError, match="does not index"):
            await _kb(stack).index_document("vault", "Private/identity.md")

    async def test_jarvis_cannot_write_into_the_excluded_folder(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Refusing the WRITE is what makes it a boundary rather than a
        filter — otherwise JARVIS could copy something sensitive into the
        one place nothing ever indexes, and nothing would reveal that it
        had."""
        with pytest.raises(KnowledgeError, match="does not touch"):
            await _kb(stack).write_note("vault", "Private/leak.md", "copied from a conversation")

        assert not (vault / "Private" / "leak.md").exists()

    async def test_moving_a_note_into_the_excluded_folder_purges_its_chunks(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """The owner's escape hatch. Realising a note is sensitive and
        dragging it into Private/ must actually remove it from the index,
        not merely stop refreshing it."""
        write_note(vault, "oops.md", "# Oops\nMy passport number is AE 4142768 exactly.")
        await _kb(stack).index_vault("vault")
        assert await _kb(stack).search("My passport number is AE 4142768 exactly")

        (vault / "Private").mkdir(exist_ok=True)
        (vault / "oops.md").rename(vault / "Private" / "oops.md")
        result = await _kb(stack).index_vault("vault")

        assert result.documents_deleted == 1
        assert await _kb(stack).search("My passport number is AE 4142768 exactly") == []

    async def test_a_nested_private_folder_is_excluded_too(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Regression, and it leaked for real.

        The first version matched only the FIRST path segment. The owner
        then copied a second vault structure in, carrying its own
        ``JARVIS_Brain_v2/Private/Identity/`` with a passport number, home
        address, phone and student ID — and the next sweep indexed every
        one of them. Nothing warned; to the indexer it was an ordinary
        folder one level down.
        """
        write_note(
            vault,
            "Brain_v2/Private/Identity/passport.md",
            "# Passport\nSeries AE number 4142768 expires 2035.",
        )
        write_note(vault, "Brain_v2/Skills/python.md", "# Python\nA language he uses.")

        result = await _kb(stack).index_vault("vault")

        assert result.documents_scanned == 1, "only the non-private note should be scanned"
        assert await _kb(stack).search("Series AE number 4142768 expires 2035") == []

    async def test_a_note_merely_named_private_is_still_indexed(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """The exclusion is about folders. Treating a filename as a
        boundary would silently drop a document the owner expected to be
        searchable — a surprise in the opposite direction."""
        write_note(vault, "private.md", "# Private\nThoughts about privacy engineering.")
        result = await _kb(stack).index_vault("vault")
        assert result.documents_indexed == 1


class TestFollowingLinksBetweenNotes:
    """``linked_chunks`` — structural retrieval alongside semantic.

    The motivating measurement: on a 210-note interlinked vault, "who am I,
    what am I studying, what are my projects" retrieved ONE chunk, because
    a hub note is one sentence and sixteen links. Similarity answers "what
    is worded like this"; the useful answer was "what this note points at".
    """

    async def test_it_returns_the_notes_a_note_links_to(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "hub.md", "# Hub\nCentral node.\n\n- [[education]]\n- [[career]]\n")
        write_note(vault, "education.md", "# Education\nFoundation student at the university.")
        write_note(vault, "career.md", "# Career\nFreelance developer since 2022.")
        await _kb(stack).index_vault("vault")

        linked = await _kb(stack).linked_chunks("vault", "hub.md")

        assert sorted(c.doc_path for c in linked) == ["career.md", "education.md"]

    async def test_links_are_read_from_the_file_not_the_index(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """A bare "## Related" list is dropped at chunk time for having no
        prose, so the links exist on disk and not in the index. Reading the
        note is what makes them usable."""
        write_note(vault, "hub.md", "# Hub\nCentral node.\n\n## Related\n\n- [[target]]\n")
        write_note(vault, "target.md", "# Target\nThe note being pointed at.")
        await _kb(stack).index_vault("vault")

        # Prove the premise: the link list is genuinely not indexed.
        chunks = await _kb(stack).search("The note being pointed at")
        assert all("[[target]]" not in c.text for c in chunks)

        linked = await _kb(stack).linked_chunks("vault", "hub.md")
        assert [c.doc_path for c in linked] == ["target.md"]

    async def test_a_link_carries_no_score_because_it_was_not_matched(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Inventing a similarity here would let a structural neighbour
        outrank a real semantic hit."""
        write_note(vault, "a.md", "# A\nSomething.\n\n- [[b]]\n")
        write_note(vault, "b.md", "# B\nSomething else entirely.")
        await _kb(stack).index_vault("vault")

        linked = await _kb(stack).linked_chunks("vault", "a.md")
        assert linked and all(c.score is None for c in linked)

    @pytest.mark.parametrize(
        "link",
        ["[[target]]", "[[target|an alias]]", "[[target#a heading]]", "[[notes/target]]"],
    )
    async def test_link_syntaxes_all_resolve(
        self, stack: KnowledgeStack, vault: Path, link: str
    ) -> None:
        write_note(vault, "hub.md", f"# Hub\nCentral.\n\n- {link}\n")
        write_note(vault, "notes/target.md", "# Target\nThe destination note.")
        await _kb(stack).index_vault("vault")

        linked = await _kb(stack).linked_chunks("vault", "hub.md")
        assert [c.doc_path for c in linked] == ["notes/target.md"]

    async def test_an_ambiguous_bare_title_is_skipped_not_guessed(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Two notes share a filename. Picking one would be arbitrary, and
        the wrong note is worse than no note."""
        write_note(vault, "hub.md", "# Hub\nCentral.\n\n- [[notes]]\n")
        write_note(vault, "a/notes.md", "# Notes\nFirst set of notes here.")
        write_note(vault, "b/notes.md", "# Notes\nSecond set of notes here.")
        await _kb(stack).index_vault("vault")

        assert await _kb(stack).linked_chunks("vault", "hub.md") == []

    async def test_a_link_into_an_excluded_folder_is_never_followed(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        """Otherwise a link would be a way around the boundary."""
        write_note(vault, "hub.md", "# Hub\nCentral.\n\n- [[Private/identity]]\n")
        write_note(vault, "Private/identity.md", "# Identity\nPassport AE 4142768.")
        await _kb(stack).index_vault("vault")

        assert await _kb(stack).linked_chunks("vault", "hub.md") == []

    async def test_a_link_to_a_note_that_does_not_exist_is_ignored(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        write_note(vault, "hub.md", "# Hub\nCentral.\n\n- [[nothing here]]\n")
        await _kb(stack).index_vault("vault")
        assert await _kb(stack).linked_chunks("vault", "hub.md") == []

    async def test_the_limit_is_respected(self, stack: KnowledgeStack, vault: Path) -> None:
        links = "\n".join(f"- [[n{i}]]" for i in range(8))
        write_note(vault, "hub.md", f"# Hub\nCentral.\n\n{links}\n")
        for i in range(8):
            write_note(vault, f"n{i}.md", f"# N{i}\nContent number {i} here.")
        await _kb(stack).index_vault("vault")

        assert len(await _kb(stack).linked_chunks("vault", "hub.md", limit=3)) == 3

    async def test_an_unknown_vault_yields_nothing_rather_than_raising(
        self, stack: KnowledgeStack
    ) -> None:
        """Enrichment must never be the reason a turn fails."""
        assert await _kb(stack).linked_chunks("no-such-vault", "a.md") == []
