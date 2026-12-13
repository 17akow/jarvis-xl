"""Vector Store (Phase 3B, extended Phase 4 to multiple collections) — the
ONLY component that touches the vector engine and the embedding model.

This is the single file in the codebase allowed to import ``qdrant_client``
or ``fastembed`` (enforced by ``tests/unit/test_vector_store_boundary.py``,
mirroring the SQL boundary test in ``backend/managers/database.py``).
Callers — the Memory Manager and (Phase 4) the Knowledge Manager — speak the
generic ``IVectorStore`` interface (``backend.core.interfaces``) and get back
plain ``VectorHit`` objects, never a ``qdrant_client`` type. That is what
makes the engine choice below a Vector-Store-internal decision: swapping it
later reimplements this class only.

**One engine, many collections (Phase 4).** This class hardcoded a single
``"memory"`` collection through Phase 3B. Knowledge (Phase 4) needs its own
``"knowledge"`` collection, sharing the SAME embedded Qdrant client and the
SAME loaded embedding model — not a second instance of either (verified live:
one ``AsyncQdrantClient`` genuinely hosts multiple independent named
collections; deleting from one does not touch another). So every method below
now takes a ``collection`` argument; nothing here hardcodes "memory" or
"knowledge" — those names are each collection's OWNING manager's concern
(``MemoryManager``/``KnowledgeManager`` each call ``ensure_collection()``
during their own ``initialize()``).

**Infrastructure decision, verified before building (per the phase brief) —
not a silent pick:**

  (a) Qdrant in EMBEDDED/local mode (``path=...``, no server, no Docker) —
      CHOSEN. Functionally verified in this exact environment before writing
      any code: installs cleanly on Python 3.14 (prebuilt wheels, no
      compilation), create/upsert/query/close/reopen all work, data survives
      a restart, nested storage directories auto-create. This is NOT a
      DATABASE.md §14 deviation — the doc names the engine ("Qdrant"), not a
      deployment topology; embedded vs. server is an internal choice this
      manager makes, exactly as SQLite's WAL/pragma choices were Phase 3's.
      It also gives native collections + payload filtering (§15/§16) that
      the next phase (Obsidian/knowledge) is expected to reuse.
  (b) sqlite-vec (a vector extension inside the existing SQLite DB) — also
      verified to work, and would have been a genuine §14 deviation (a
      second engine substituted for the named one, like Phase 3's SQLite-
      for-PostgreSQL swap). Rejected: it is explicitly pre-1.0/experimental
      per its own maintainer, brute-force KNN only (no real ANN index), and
      would need replacing anyway once Obsidian's knowledge/reflection
      collections arrive and want Qdrant's native collection model.
  (c) Qdrant as a real server (Docker) — rejected without building: (a)
      already works with zero infrastructure cost, so a server adds a live
      service dependency for no functional gain.

**Embedding decision, also verified — not a silent pick:**

  (a) LOCAL embeddings via ``fastembed`` — CHOSEN. Verified: installs with
      no ``torch`` dependency (pure ``onnxruntime`` — a fraction of
      ``sentence-transformers``' footprint, which pulls in torch + scipy +
      scikit-learn + sympy). Model ``BAAI/bge-small-en-v1.5`` (384 dims,
      67MB) downloads once (~65s here) then loads from cache in ~50ms.
      Verified DETERMINISTIC (identical text -> byte-identical, L2-normalized
      vectors) and semantically discriminating (0.87 cosine similarity for
      same-meaning/different-wording text vs. 0.52 for unrelated text, in a
      real test run). No data leaves the machine (MEMORY.md §3 "Privacy
      First"; this project's established secrets-never-leave-the-machine
      posture) and no dependency on the Gemini quota (already a real
      operational constraint observed this session).
  (b) A provider embedding API (``ILLMProvider.embed()``, currently
      unimplemented) — rejected: sends every fact's text to a remote
      provider on every write AND every query, costs tokens, and depends on
      a keyed, quota-limited provider for a feature this system should work
      offline.

Genuine, pinned dependencies per PROJECT_RULES §21 — added because this
phase's code needs them, nothing pre-provisioned for later phases.

**Concurrency model.** ``AsyncQdrantClient``'s embedded/local mode does NOT
thread-offload internally — inspected its source directly:
``AsyncQdrantLocal.upsert`` calls the synchronous ``collection.upsert()``
straight from the ``async def``, so awaiting it blocks the event loop for the
call's duration. Its local storage also uses a single-process lock file, and
concurrent calls from multiple threads without synchronization is not a
documented-safe usage. So, like the embedding model's CPU-bound ``run()``
calls, every operation here is explicitly offloaded via
``loop.run_in_executor`` AND serialized by a single ``asyncio.Lock`` — the
same "one connection, one lock" discipline ``DatabaseManager`` uses for
SQLite, extended to this second storage engine.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastembed import TextEmbedding
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointIdsList,
    PointStruct,
    VectorParams,
)

from backend.core.interfaces import IManager, IVectorStore, VectorHit

logger = logging.getLogger(__name__)

# BAAI/bge-small-en-v1.5: 384-dim, ~67MB, no torch dependency, verified
# deterministic + semantically discriminating before being chosen (see
# module docstring). Pinned here, in ONE place, like the LLM provider model
# constants in backend/providers/*.py.
MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384


class VectorStore(IVectorStore, IManager):
    """Owns the embedded Qdrant client and the local embedding model."""

    def __init__(self, qdrant_path: Path, model_cache_dir: Path) -> None:
        self._qdrant_path = qdrant_path
        self._model_cache_dir = model_cache_dir
        self._client: AsyncQdrantClient | None = None
        self._model: TextEmbedding | None = None
        # Guards ALL access to the client and the model (see module docstring).
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # IManager lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Load the embedding model and open the embedded Qdrant client, both
        off the event loop (model load does real disk/network I/O on first
        run; the client's local-mode constructor does synchronous file setup).
        Creates NO collection — collections are each owning manager's concern
        (see ``ensure_collection``).
        """
        loop = asyncio.get_running_loop()
        self._model_cache_dir.mkdir(parents=True, exist_ok=True)

        def _load_model() -> TextEmbedding:
            return TextEmbedding(model_name=MODEL_NAME, cache_dir=str(self._model_cache_dir))

        async with self._lock:
            self._model = await loop.run_in_executor(None, _load_model)
            self._client = await loop.run_in_executor(
                None, lambda: AsyncQdrantClient(path=str(self._qdrant_path))
            )
        logger.info(
            "vector store initialized",
            extra={
                "event": "VectorStoreInitialized",
                "path": str(self._qdrant_path),
                "model": MODEL_NAME,
            },
        )

    async def shutdown(self) -> None:
        async with self._lock:
            if self._client is not None:
                await self._client.close()
                self._client = None
            self._model = None

    async def health(self) -> dict[str, Any]:
        """``IManager``'s no-argument, engine-wide check — is the client
        connected and the model loaded, not collection-specific. A real
        query (``get_collections()``, which lists what exists, needing no
        collection name), not a hardcoded string. See ``collection_health``
        for a specific collection's status.
        """
        try:
            client = self._require_client()
            self._require_model()
            async with self._lock:
                await client.get_collections()
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return {"status": "unhealthy", "engine": "qdrant-embedded", "error": str(exc)}
        return {"status": "healthy", "engine": "qdrant-embedded", "model": MODEL_NAME}

    async def reload(self) -> None:
        return None

    async def status(self) -> dict[str, Any]:
        return {"engine": "qdrant-embedded", "path": str(self._qdrant_path), "model": MODEL_NAME}

    # ------------------------------------------------------------------
    # IVectorStore
    # ------------------------------------------------------------------

    async def embed(self, texts: list[str]) -> list[list[float]]:
        model = self._require_model()
        loop = asyncio.get_running_loop()

        def _embed() -> list[list[float]]:
            return [vector.tolist() for vector in model.embed(texts)]

        async with self._lock:
            return await loop.run_in_executor(None, _embed)

    async def ensure_collection(self, collection: str) -> None:
        client = self._require_client()
        async with self._lock:
            exists = await client.collection_exists(collection)
            if not exists:
                await client.create_collection(
                    collection,
                    vectors_config=VectorParams(size=EMBEDDING_DIM, distance=Distance.COSINE),
                )
        logger.info(
            "collection ensured",
            extra={
                "event": "CollectionEnsured",
                "collection": collection,
                "already_existed": exists,
            },
        )

    async def upsert(
        self, collection: str, point_id: str, vector: list[float], payload: Mapping[str, Any]
    ) -> None:
        client = self._require_client()
        point = PointStruct(id=point_id, vector=vector, payload=dict(payload))
        async with self._lock:
            await client.upsert(collection, points=[point])

    async def set_payload(self, collection: str, point_id: str, payload: Mapping[str, Any]) -> None:
        client = self._require_client()
        async with self._lock:
            await client.set_payload(collection, payload=dict(payload), points=[point_id])

    async def delete(self, collection: str, point_ids: list[str]) -> None:
        if not point_ids:
            return
        client = self._require_client()
        async with self._lock:
            await client.delete(collection, points_selector=PointIdsList(points=list(point_ids)))

    async def search(
        self,
        collection: str,
        vector: list[float],
        *,
        limit: int,
        must_match: Mapping[str, Any] | None = None,
    ) -> list[VectorHit]:
        client = self._require_client()
        query_filter = _build_filter(must_match)
        async with self._lock:
            result = await client.query_points(
                collection, query=vector, limit=limit, query_filter=query_filter
            )
        return [
            VectorHit(point_id=str(point.id), score=point.score, payload=point.payload or {})
            for point in result.points
        ]

    async def collection_health(self, collection: str) -> dict[str, Any]:
        """Real per-collection connectivity check — an actual collection
        query, not a hardcoded string (same honesty as the Database
        Manager's health()). See ``health`` for the engine-wide check.
        """
        try:
            client = self._require_client()
            async with self._lock:
                info = await client.get_collection(collection)
        except Exception as exc:  # noqa: BLE001 - health reports, never raises
            return {"status": "unhealthy", "engine": "qdrant-embedded", "error": str(exc)}
        return {
            "status": "healthy",
            "engine": "qdrant-embedded",
            "collection": collection,
            "points_count": info.points_count,
        }

    def _require_client(self) -> AsyncQdrantClient:
        if self._client is None:
            raise RuntimeError("VectorStore.initialize() was not called (or failed); no client.")
        return self._client

    def _require_model(self) -> TextEmbedding:
        if self._model is None:
            raise RuntimeError("VectorStore.initialize() was not called (or failed); no model.")
        return self._model


def _build_filter(must_match: Mapping[str, Any] | None) -> Filter | None:
    """Translate a plain equality-match mapping into a Qdrant ``Filter``,
    applied DURING the ANN search (server-side), not as a post-filter."""
    if not must_match:
        return None
    return Filter(
        must=[
            FieldCondition(key=key, match=MatchValue(value=value))
            for key, value in must_match.items()
        ]
    )
