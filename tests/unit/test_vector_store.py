"""VectorStore (Phase 3B, extended Phase 4 to multiple collections):
lifecycle, real health check, idempotent collection creation, the
upsert/search/set_payload/delete contract, and collection isolation —
against the REAL embedded Qdrant client and the REAL local embedding model
(the model is cheap to reuse once cached; see test_semantic_recall.py's
module docstring for the shared cache-dir rationale).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from backend.managers.vector_store import EMBEDDING_DIM, VectorStore
from backend.security.blocklist import PROJECT_ROOT

pytestmark = pytest.mark.integration

_MODEL_CACHE = PROJECT_ROOT / "data" / "models"


def _pid() -> str:
    """A fresh point id. Qdrant's LOCAL mode requires point ids to be a
    valid UUID (or unsigned int) — exactly why MemoryManager/KnowledgeManager
    use their own row's str(uuid.uuid4()) as the vector point id; a bare
    test string like "p1" is rejected, found live writing these tests.
    """
    return str(uuid.uuid4())


class TestLifecycle:
    async def test_ensure_collection_creates_it(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("memory")
            health = await store.collection_health("memory")
            assert health["status"] == "healthy"
            assert health["collection"] == "memory"
        finally:
            await store.shutdown()

    async def test_initialize_creates_no_collection(self, tmp_path: Path) -> None:
        """Phase 4: collections are each owning manager's concern now —
        initialize() itself must not hardcode any collection name.
        """
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            health = await store.collection_health("memory")
            assert health["status"] == "unhealthy"  # nobody ensured it yet
        finally:
            await store.shutdown()

    async def test_collection_creation_is_idempotent_across_restart(self, tmp_path: Path) -> None:
        qdrant_path = tmp_path / "qdrant"
        first = VectorStore(qdrant_path, _MODEL_CACHE)
        await first.initialize()
        await first.ensure_collection("memory")
        await first.upsert("memory", _pid(), [0.1] * EMBEDDING_DIM, {"x": 1})
        await first.shutdown()

        # A fresh instance over the SAME on-disk collection must not fail or
        # wipe existing data just because the collection already exists.
        second = VectorStore(qdrant_path, _MODEL_CACHE)
        await second.initialize()
        try:
            await second.ensure_collection("memory")  # already exists — idempotent
            health = await second.collection_health("memory")
            assert health["points_count"] == 1
        finally:
            await second.shutdown()

    async def test_health_reports_unhealthy_before_initialize(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        health = await store.collection_health("memory")
        assert health["status"] == "unhealthy"


class TestUpsertSearchSetPayloadDelete:
    async def test_upsert_then_search_finds_the_point(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("memory")
            point_id = _pid()
            [vector] = await store.embed(["hello world"])
            await store.upsert(
                "memory", point_id, vector, {"subject": "greeting", "is_current": True}
            )
            hits = await store.search("memory", vector, limit=5)
            assert hits and hits[0].point_id == point_id
            assert hits[0].payload["subject"] == "greeting"
        finally:
            await store.shutdown()

    async def test_must_match_filters_search_results(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("memory")
            current_id, superseded_id = _pid(), _pid()
            [vector] = await store.embed(["hello world"])
            await store.upsert("memory", current_id, vector, {"is_current": True})
            await store.upsert("memory", superseded_id, vector, {"is_current": False})

            only_current = await store.search(
                "memory", vector, limit=10, must_match={"is_current": True}
            )
            assert {hit.point_id for hit in only_current} == {current_id}
        finally:
            await store.shutdown()

    async def test_set_payload_updates_without_touching_the_vector(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("memory")
            point_id = _pid()
            [vector] = await store.embed(["hello world"])
            await store.upsert("memory", point_id, vector, {"is_current": True})
            await store.set_payload("memory", point_id, {"is_current": False})

            hits = await store.search("memory", vector, limit=5, must_match={"is_current": False})
            assert {hit.point_id for hit in hits} == {point_id}
        finally:
            await store.shutdown()

    async def test_delete_removes_the_point(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("knowledge")
            point_id = _pid()
            [vector] = await store.embed(["a chunk of text"])
            await store.upsert("knowledge", point_id, vector, {"doc": "note.md"})
            assert (await store.collection_health("knowledge"))["points_count"] == 1

            await store.delete("knowledge", [point_id])

            assert (await store.collection_health("knowledge"))["points_count"] == 0
            hits = await store.search("knowledge", vector, limit=5)
            assert hits == []
        finally:
            await store.shutdown()

    async def test_delete_of_an_unknown_point_is_a_no_op(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("knowledge")
            await store.delete("knowledge", [_pid()])  # must not raise
        finally:
            await store.shutdown()


class TestCollectionIsolation:
    """Phase 4: one engine, one embedding model, but "memory" and
    "knowledge" must never see each other's points.
    """

    async def test_two_collections_are_independent(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            await store.ensure_collection("memory")
            await store.ensure_collection("knowledge")
            [vector] = await store.embed(["shared text"])

            mem_id, know_id = _pid(), _pid()
            await store.upsert("memory", mem_id, vector, {"kind": "fact"})
            await store.upsert("knowledge", know_id, vector, {"kind": "chunk"})

            mem_hits = await store.search("memory", vector, limit=10)
            know_hits = await store.search("knowledge", vector, limit=10)

            assert {h.point_id for h in mem_hits} == {mem_id}
            assert {h.point_id for h in know_hits} == {know_id}
            # Deleting from one collection must not touch the other.
            await store.delete("memory", [mem_id])
            assert (await store.collection_health("memory"))["points_count"] == 0
            assert (await store.collection_health("knowledge"))["points_count"] == 1
        finally:
            await store.shutdown()


class TestEmbeddingContract:
    async def test_embed_is_deterministic(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            v1 = await store.embed(["the quick brown fox"])
            v2 = await store.embed(["the quick brown fox"])
            assert v1 == v2
            assert len(v1[0]) == EMBEDDING_DIM
        finally:
            await store.shutdown()

    async def test_embed_preserves_input_order(self, tmp_path: Path) -> None:
        store = VectorStore(tmp_path / "qdrant", _MODEL_CACHE)
        await store.initialize()
        try:
            vectors = await store.embed(["alpha", "beta", "gamma"])
            assert len(vectors) == 3
            individually = [
                (await store.embed(["alpha"]))[0],
                (await store.embed(["beta"]))[0],
                (await store.embed(["gamma"]))[0],
            ]
            assert vectors == individually
        finally:
            await store.shutdown()
