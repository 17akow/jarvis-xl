"""Memory Manager (Phase 3, extended 3B): mandatory provenance, non-destructive
conflict versioning, structured + semantic recall, secret redaction, audited
writes, and two-store consistency. Runs against a real Database Manager +
SQLite and a hermetic ``FakeVectorStore`` (deterministic hashing embeddings —
mechanics only; real semantic-quality proof lives in
``tests/unit/test_semantic_recall.py`` against the real model).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.memory_harness import MemoryStack, open_stack, provenance
from tests.fixtures.vector_store_fake import FakeVectorStore

from backend.core.logging import register_secret
from backend.managers.memory_manager import MemoryManager, MemoryProvenanceError


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[MemoryStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


def _mem(stack: MemoryStack) -> MemoryManager:
    return stack.memory


def _vectors(stack: MemoryStack) -> FakeVectorStore:
    assert isinstance(stack.vectors, FakeVectorStore)
    return stack.vectors


class TestProvenanceIsMandatory:
    async def test_a_fact_stores_with_full_provenance(self, stack: MemoryStack) -> None:
        fact = await _mem(stack).remember(
            subject="project deadline", value="Friday", provenance=provenance()
        )
        assert fact.value == "Friday"
        assert fact.provenance.source_type == "user_statement"
        assert fact.provenance.source_ref == "session-1"
        assert fact.provenance.created_by == "tool:remember_fact"
        assert fact.provenance.supporting_text
        assert fact.is_current is True

    @pytest.mark.parametrize("missing", ["source_ref", "created_by", "supporting_text"])
    async def test_a_fact_without_provenance_cannot_be_stored(
        self, stack: MemoryStack, missing: str
    ) -> None:
        with pytest.raises(MemoryProvenanceError):
            await _mem(stack).remember(
                subject="x", value="y", provenance=provenance(**{missing: ""})
            )

    async def test_empty_value_is_rejected(self, stack: MemoryStack) -> None:
        with pytest.raises(MemoryProvenanceError):
            await _mem(stack).remember(subject="x", value="   ", provenance=provenance())


class TestConflictDetection:
    async def test_contradiction_retains_both_latest_current(self, stack: MemoryStack) -> None:
        await _mem(stack).remember(subject="address", value="X", provenance=provenance())
        await _mem(stack).remember(subject="address", value="Y", provenance=provenance())

        current = await _mem(stack).recall(subject="address")
        assert [f.value for f in current] == ["Y"]  # latest is current

        everything = await _mem(stack).recall(subject="address", include_superseded=True)
        values = {(f.value, f.is_current) for f in everything}
        assert values == {("Y", True), ("X", False)}  # BOTH retained, X not lost

        old = next(f for f in everything if f.value == "X")
        new = next(f for f in everything if f.value == "Y")
        assert old.superseded_by == new.id  # the old one points to what replaced it
        assert old.superseded_at is not None

    async def test_same_value_is_a_reaffirmation_not_a_duplicate(self, stack: MemoryStack) -> None:
        f1 = await _mem(stack).remember(subject="pet", value="cat", provenance=provenance())
        f2 = await _mem(stack).remember(subject="pet", value="cat", provenance=provenance())
        assert f1.id == f2.id  # no new row
        allf = await _mem(stack).recall(subject="pet", include_superseded=True)
        assert len(allf) == 1

    async def test_subject_matching_is_normalized(self, stack: MemoryStack) -> None:
        await _mem(stack).remember(subject="My  Address", value="X", provenance=provenance())
        await _mem(stack).remember(subject="my address", value="Y", provenance=provenance())
        # Treated as the same subject despite case/spacing -> a conflict.
        current = await _mem(stack).recall(subject="MY ADDRESS")
        assert [f.value for f in current] == ["Y"]


class TestRecall:
    async def test_keyword_search(self, stack: MemoryStack) -> None:
        await _mem(stack).remember(subject="fav language", value="Python", provenance=provenance())
        await _mem(stack).remember(subject="fav editor", value="Neovim", provenance=provenance())
        hits = await _mem(stack).recall(query="python")
        # The exact keyword match ("Python") is the structured hit and comes
        # FIRST (Phase 3B: structured match first, semantic broadens after —
        # see TestSemanticBroadening below for the dedicated proof). The fake
        # vector store's crude hashing embedding can spuriously add a weak
        # semantic match for the shared word "fav"; real-model quality is
        # proven separately in test_semantic_recall.py, not here.
        assert hits[0].value == "Python"

    async def test_recall_recent_when_no_filter(self, stack: MemoryStack) -> None:
        await _mem(stack).remember(subject="a", value="1", provenance=provenance())
        await _mem(stack).remember(subject="b", value="2", provenance=provenance())
        recent = await _mem(stack).recall()
        assert {f.value for f in recent} == {"1", "2"}


class TestPrivacy:
    async def test_registered_secret_is_redacted_from_value_and_support(
        self, stack: MemoryStack
    ) -> None:
        register_secret("sk-TESTSECRET-xyz")
        fact = await _mem(stack).remember(
            subject="api key note",
            value="the key is sk-TESTSECRET-xyz",
            provenance=provenance(supporting_text="raw: sk-TESTSECRET-xyz"),
        )
        assert "sk-TESTSECRET-xyz" not in fact.value
        assert "sk-TESTSECRET-xyz" not in fact.provenance.supporting_text
        # And it never reached the audit log either.
        assert "sk-TESTSECRET-xyz" not in stack.audit_path.read_text()

    async def test_registered_secret_never_reaches_the_embedding_call(
        self, stack: MemoryStack
    ) -> None:
        """Redaction happens BEFORE embedding, not just before storage — a
        registered secret must never even be SENT to the embedding model,
        stored vector or not (Task 3). Checked directly against the fake's
        call log: the most precise place to prove this, since it captures
        exactly what text was handed to embed(), independent of what the
        (real or fake) model does with it afterward.
        """
        register_secret("sk-TESTSECRET-xyz")
        await _mem(stack).remember(
            subject="api key note",
            value="the key is sk-TESTSECRET-xyz",
            provenance=provenance(supporting_text="raw: sk-TESTSECRET-xyz"),
        )
        all_embedded_text = " ".join(text for call in _vectors(stack).embed_calls for text in call)
        assert "sk-TESTSECRET-xyz" not in all_embedded_text

        # The same holds for a QUERY containing a secret (recall's semantic
        # broadening redacts the query text before embedding it too).
        _vectors(stack).embed_calls.clear()
        await _mem(stack).recall(query="what about sk-TESTSECRET-xyz")
        all_query_text = " ".join(text for call in _vectors(stack).embed_calls for text in call)
        assert "sk-TESTSECRET-xyz" not in all_query_text


class TestAuditing:
    async def test_every_write_is_audited_with_provenance(self, stack: MemoryStack) -> None:
        await _mem(stack).remember(subject="deadline", value="Fri", provenance=provenance())
        await _mem(stack).remember(subject="deadline", value="Mon", provenance=provenance())

        records = [json.loads(x) for x in stack.audit_path.read_text().splitlines()]
        mem_records = [r for r in records if r["tool"] == "memory"]
        assert [r["operation"] for r in mem_records] == ["remember", "supersede"]
        assert all(r["component"] == "MemoryManager" for r in mem_records)
        # The supersede record names the provenance and the superseded id.
        assert "source=user_statement:session-1" in mem_records[1]["reason"]
        assert "superseded=" in mem_records[1]["reason"]


class TestTwoStoreConsistency:
    """Task 3's seam: a fact lives in SQLite (truth) AND the vector store
    (index). An embedding-write failure must never lose the fact, never
    leave an orphan vector, and must be recoverable via reembed_pending().
    """

    async def test_embedding_failure_leaves_the_fact_present_and_unembedded(
        self, stack: MemoryStack
    ) -> None:
        _vectors(stack).raise_on_upsert = RuntimeError("vector store unavailable")

        fact = await _mem(stack).remember(
            subject="deadline", value="Friday", provenance=provenance()
        )

        # The fact is NOT lost: still structurally recallable.
        found = await _mem(stack).recall(subject="deadline")
        assert [f.value for f in found] == ["Friday"]
        assert fact.embedded is False
        # No orphan vector: upsert never succeeded, so nothing was written.
        assert _vectors(stack).has_point("memory", fact.id) is False

    async def test_reembed_pending_backfills_a_previously_failed_write(
        self, stack: MemoryStack
    ) -> None:
        _vectors(stack).raise_on_upsert = RuntimeError("transient failure")
        fact = await _mem(stack).remember(
            subject="deadline", value="Friday", provenance=provenance()
        )
        assert fact.embedded is False

        _vectors(stack).raise_on_upsert = None  # the transient failure clears
        backfilled = await _mem(stack).reembed_pending()

        assert backfilled == 1
        assert _vectors(stack).has_point("memory", fact.id) is True
        refetched = await _mem(stack).recall(subject="deadline")
        assert refetched[0].embedded is True

    async def test_embedding_failure_on_supersede_does_not_lose_the_new_fact(
        self, stack: MemoryStack
    ) -> None:
        await _mem(stack).remember(subject="deadline", value="Friday", provenance=provenance())
        _vectors(stack).raise_on_upsert = RuntimeError("down")

        # The SQLite supersede must still happen even though embedding fails.
        await _mem(stack).remember(subject="deadline", value="Monday", provenance=provenance())

        current = await _mem(stack).recall(subject="deadline")
        assert [f.value for f in current] == ["Monday"]
        everything = await _mem(stack).recall(subject="deadline", include_superseded=True)
        assert {f.value for f in everything} == {"Friday", "Monday"}  # nothing lost either side

    async def test_initialize_backfills_pending_embeddings_at_startup(self, tmp_path: Path) -> None:
        vectors = FakeVectorStore(raise_on_upsert=RuntimeError("down at write time"))
        stack = await open_stack(tmp_path, vector_store=vectors)
        try:
            fact = await stack.memory.remember(
                subject="deadline", value="Friday", provenance=provenance()
            )
            assert fact.embedded is False
        finally:
            await stack.close()

        # "restart": a fresh MemoryManager over the same DB, vector store now
        # healthy — initialize() should backfill the pending embedding.
        vectors2 = FakeVectorStore()
        from backend.managers.database import DatabaseManager
        from backend.security.audit import AuditLog

        db2 = DatabaseManager(stack.db_path)
        await db2.initialize()
        try:
            memory2 = MemoryManager(db2, vectors2, AuditLog(stack.audit_path))
            await memory2.initialize()
            refetched = await memory2.recall(subject="deadline")
            assert refetched[0].embedded is True
            assert vectors2.has_point("memory", refetched[0].id) is True
        finally:
            await db2.shutdown()


class TestSemanticBroadeningMechanics:
    """The merge/dedup/filter mechanics of Phase 3B's recall — proven with
    the fast, deterministic FakeVectorStore. The actual semantic-QUALITY
    claim ("different wording, same meaning") is proven separately against
    the real embedding model in test_semantic_recall.py.
    """

    async def test_a_superseded_fact_never_surfaces_as_current_via_semantic_search(
        self, stack: MemoryStack
    ) -> None:
        old = await _mem(stack).remember(
            subject="address", value="123 Old St", provenance=provenance()
        )
        await _mem(stack).remember(subject="address", value="456 New Ave", provenance=provenance())
        # The old fact's vector payload must have flipped to is_current=False.
        assert _vectors(stack).payload_of("memory", old.id) == {
            "subject": "address",
            "source_ref": "session-1",
            "is_current": False,
        }

        # A semantic query about the topic must return the CURRENT value,
        # never the superseded one, even though both are embedded and both
        # would otherwise be similar hits for the same query text.
        hits = await _mem(stack).recall(query="address")
        values = {f.value for f in hits}
        assert "456 New Ave" in values
        assert "123 Old St" not in values

        # Explicitly asking for history still finds the old one (auditable).
        history = await _mem(stack).recall(query="address", include_superseded=True)
        assert "123 Old St" in {f.value for f in history}

    async def test_provenance_survives_a_semantically_resolved_hit(
        self, stack: MemoryStack
    ) -> None:
        await _mem(stack).remember(
            subject="favorite color",
            value="blue",
            provenance=provenance(source_ref="session-xyz", created_by="tool:remember_fact"),
        )
        hits = await _mem(stack).recall(query="favorite color")
        assert hits
        assert hits[0].provenance.source_ref == "session-xyz"
        assert hits[0].provenance.created_by == "tool:remember_fact"
        assert hits[0].provenance.supporting_text

    async def test_a_vector_store_failure_during_search_falls_back_to_structured_only(
        self, stack: MemoryStack
    ) -> None:
        await _mem(stack).remember(subject="deadline", value="Friday", provenance=provenance())
        _vectors(stack).raise_on_embed = RuntimeError("embedding model crashed")

        # Must not raise — MEMORY.md §28: memory failures never crash the app.
        hits = await _mem(stack).recall(query="deadline")
        assert [f.value for f in hits] == ["Friday"]  # structured match still works
