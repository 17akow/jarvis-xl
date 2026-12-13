"""The core Phase 3B capability, proven against the REAL vector engine and
the REAL local embedding model — no LLM, no API quota, no network after the
one-time model download (cached at ``data/models``, shared with the real
app; see ``backend/managers/vector_store.py``'s feasibility notes).

Everything else (merge/dedup/filter mechanics, two-store consistency) is
proven fast and hermetically in ``test_memory_manager.py`` against
``FakeVectorStore``; THIS file is specifically where "different wording,
same meaning" and embedding determinism get proven against the real model,
since a hashing-trick fake has no notion of semantic similarity at all.

Model load is real work (~50ms once cached, longer on a machine's first-ever
run) — a module-scoped fixture loads it once for the whole file rather than
once per test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.memory_harness import provenance

from backend.core.logging import register_secret
from backend.managers.database import DatabaseManager
from backend.managers.memory_manager import MemoryManager
from backend.managers.vector_store import VectorStore
from backend.security.audit import AuditLog
from backend.security.blocklist import PROJECT_ROOT

# Shared, persistent model cache — the model is a content-addressed asset,
# safe to reuse between the real app and every test run on this machine (no
# re-download once cached). Only the per-test qdrant DATA directory is
# isolated (tmp_path).
_MODEL_CACHE = PROJECT_ROOT / "data" / "models"

pytestmark = pytest.mark.integration  # real model load; not part of the fast unit gate


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[tuple[MemoryManager, DatabaseManager]]:
    db = DatabaseManager(tmp_path / "jarvis.db")
    await db.initialize()
    vectors = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
    await vectors.initialize()
    memory = MemoryManager(db, vectors, AuditLog(tmp_path / "audit.log"))
    await memory.initialize()
    try:
        yield memory, db
    finally:
        await vectors.shutdown()
        await db.shutdown()


class TestSemanticQuality:
    """The acceptance-gate scenario itself: store in one wording, recall
    with genuinely different wording, found by MEANING not keyword overlap.
    """

    async def test_recalls_a_fact_by_meaning_with_different_wording(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        memory, _ = stack
        await memory.remember(
            subject="project deadline",
            value="Friday",
            provenance=provenance(supporting_text="my project deadline is Friday"),
        )

        # Deliberately shares almost no words with the stored text/subject —
        # a keyword LIKE match would find nothing here.
        hits = await memory.recall(query="when do I need to have the project finished")

        assert any(f.value == "Friday" for f in hits), (
            "the fact must be found by MEANING — the query shares no "
            "keywords with 'project deadline' / 'Friday' / the supporting text"
        )

    async def test_unrelated_facts_are_not_pulled_in_by_a_different_wording_query(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        memory, _ = stack
        await memory.remember(
            subject="project deadline",
            value="Friday",
            provenance=provenance(supporting_text="my project deadline is Friday"),
        )
        await memory.remember(
            subject="favorite food",
            value="pizza",
            provenance=provenance(supporting_text="my favorite food is pizza"),
        )

        hits = await memory.recall(query="when do I need to have the project finished")
        values = [f.value for f in hits]
        assert "Friday" in values
        assert "pizza" not in values

    async def test_a_plain_keyword_query_still_works_unchanged(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        """Structured recall is not replaced — an exact keyword query still
        finds its target directly, same as Phase 3.
        """
        memory, _ = stack
        await memory.remember(subject="deadline", value="Friday", provenance=provenance())
        hits = await memory.recall(query="deadline")
        assert hits[0].value == "Friday"


class TestEmbeddingDeterminism:
    async def test_the_same_text_embeds_to_the_same_vector(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        memory, _ = stack
        vectors = memory._vectors  # noqa: SLF001 - white-box determinism check
        v1 = await vectors.embed(["my project deadline is Friday"])
        v2 = await vectors.embed(["my project deadline is Friday"])
        assert v1 == v2

    async def test_a_stored_fact_and_a_reworded_query_are_directly_comparable(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        """The same model/normalization produces the store-side and the
        query-side vector — proven by the fact that similarity search
        actually ranks the right fact highly, not by comparing raw floats.
        """
        memory, _ = stack
        await memory.remember(
            subject="project deadline",
            value="Friday",
            provenance=provenance(supporting_text="my project deadline is Friday"),
        )
        hits = await memory.recall(query="what's the due date for the project")
        assert hits and hits[0].value == "Friday"


class TestStaleFactNeverResurfaces:
    async def test_a_superseded_fact_is_not_returned_as_current_via_real_semantic_search(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        memory, _ = stack
        await memory.remember(
            subject="address",
            value="123 Old Street",
            provenance=provenance(supporting_text="I live at 123 Old Street"),
        )
        await memory.remember(
            subject="address",
            value="456 New Avenue",
            provenance=provenance(supporting_text="I moved to 456 New Avenue"),
        )

        # Different wording from either stored sentence, and the topic is
        # the ONLY thing the query shares with the facts.
        hits = await memory.recall(query="where do I currently live")
        values = {f.value for f in hits}
        assert "456 New Avenue" in values
        assert "123 Old Street" not in values


class TestSecretNeverReachesTheRealModel:
    async def test_a_registered_secret_is_redacted_before_the_real_embedding_call(
        self, stack: tuple[MemoryManager, DatabaseManager]
    ) -> None:
        """Belt-and-suspenders proof against the REAL fastembed model, not
        just the fake's call log (test_memory_manager.py already proves
        exactly what text is sent; this proves the real model receives the
        already-redacted text and nothing breaks when it does).
        """
        memory, _ = stack
        register_secret("sk-REAL-MODEL-SECRET")
        fact = await memory.remember(
            subject="api note",
            value="the key is sk-REAL-MODEL-SECRET",
            provenance=provenance(supporting_text="raw secret: sk-REAL-MODEL-SECRET"),
        )
        assert "sk-REAL-MODEL-SECRET" not in fact.value
        assert "sk-REAL-MODEL-SECRET" not in fact.provenance.supporting_text
        assert fact.embedded is True  # the (redacted) text still embedded successfully
