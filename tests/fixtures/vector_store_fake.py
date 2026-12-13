"""In-memory fake IVectorStore — no qdrant, no fastembed, no model download,
no network, ever.

Used by unit/integration tests that exercise the Memory Manager's (and,
Phase 4, the Knowledge Manager's) two-store write/read PATH (write both
stores, merge structured+semantic recall, supersede flips is_current,
backfill re-embeds) without paying the real embedding model's download/load
cost. Exactly how ``FakeProvider`` stands in for a real ``ILLMProvider`` —
the mechanics are proven here; the REAL semantic-quality claim ("different
wording, same meaning") is proven separately against the real ``VectorStore``
in ``tests/unit/test_semantic_recall.py``.

The embedding here is a deterministic hashing-trick bag-of-words vector: same
text -> same vector always; texts sharing words score more similar than
texts sharing none. It is NOT a semantic embedding (it has no notion of
meaning/synonyms) — good enough to test merge/dedup/filter/supersede
mechanics, not a substitute for the real-model proof.

Collections are independent namespaces (Phase 4: one shared fake, many named
collections — "memory" and "knowledge" never see each other's points),
mirroring the real ``VectorStore``'s one-engine-many-collections design.

Excluded from mypy --strict like the rest of tests/fixtures/.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from backend.core.interfaces import IVectorStore, VectorHit

_DIM = 32


def _hash_embed(text: str) -> list[float]:
    vector = [0.0] * _DIM
    for token in text.lower().split():
        bucket = int(hashlib.sha256(token.encode("utf-8")).hexdigest(), 16) % _DIM
        vector[bucket] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@dataclass
class _Point:
    vector: list[float]
    payload: dict[str, Any]


@dataclass
class _Collection:
    points: dict[str, _Point] = field(default_factory=dict)


class FakeVectorStore(IVectorStore):
    def __init__(
        self,
        *,
        raise_on_embed: Exception | None = None,
        raise_on_upsert: Exception | None = None,
    ) -> None:
        self.raise_on_embed = raise_on_embed
        self.raise_on_upsert = raise_on_upsert
        self._collections: dict[str, _Collection] = defaultdict(_Collection)
        self.embed_calls: list[list[str]] = []
        self.upsert_calls: list[tuple[str, str]] = []  # (collection, point_id)
        self.set_payload_calls: list[tuple[str, str]] = []
        self.delete_calls: list[tuple[str, list[str]]] = []
        self.ensured_collections: list[str] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls.append(list(texts))
        if self.raise_on_embed is not None:
            raise self.raise_on_embed
        return [_hash_embed(text) for text in texts]

    async def ensure_collection(self, collection: str) -> None:
        self.ensured_collections.append(collection)
        self._collections[collection]  # noqa: B018 - touch to create via defaultdict

    async def upsert(
        self, collection: str, point_id: str, vector: list[float], payload: Mapping[str, Any]
    ) -> None:
        if self.raise_on_upsert is not None:
            raise self.raise_on_upsert
        self.upsert_calls.append((collection, point_id))
        self._collections[collection].points[point_id] = _Point(
            vector=list(vector), payload=dict(payload)
        )

    async def set_payload(self, collection: str, point_id: str, payload: Mapping[str, Any]) -> None:
        self.set_payload_calls.append((collection, point_id))
        existing = self._collections[collection].points.get(point_id)
        if existing is None:
            # Mirrors real Qdrant: set_payload on a point that was never
            # upserted (e.g. a fact whose embedding write earlier failed) is
            # a no-op, not an error — there is nothing to update.
            return
        existing.payload.update(payload)

    async def delete(self, collection: str, point_ids: list[str]) -> None:
        self.delete_calls.append((collection, list(point_ids)))
        points = self._collections[collection].points
        for point_id in point_ids:
            points.pop(point_id, None)  # a missing id is a no-op, not an error

    async def search(
        self,
        collection: str,
        vector: list[float],
        *,
        limit: int,
        must_match: Mapping[str, Any] | None = None,
    ) -> list[VectorHit]:
        candidates = [
            (point_id, point)
            for point_id, point in self._collections[collection].points.items()
            if _matches(point.payload, must_match)
        ]
        scored = [
            (point_id, _cosine(vector, point.vector), point) for point_id, point in candidates
        ]
        scored.sort(key=lambda item: item[1], reverse=True)
        return [
            VectorHit(point_id=point_id, score=score, payload=dict(point.payload))
            for point_id, score, point in scored[:limit]
        ]

    async def collection_health(self, collection: str) -> dict[str, Any]:
        return {
            "status": "healthy",
            "engine": "fake",
            "collection": collection,
            "points_count": len(self._collections[collection].points),
        }

    # ------------------------------------------------------------------
    # test-only introspection
    # ------------------------------------------------------------------

    def has_point(self, collection: str, point_id: str) -> bool:
        return point_id in self._collections[collection].points

    def payload_of(self, collection: str, point_id: str) -> dict[str, Any] | None:
        point = self._collections[collection].points.get(point_id)
        return dict(point.payload) if point is not None else None

    def point_count(self, collection: str) -> int:
        return len(self._collections[collection].points)


def _matches(payload: Mapping[str, Any], must_match: Mapping[str, Any] | None) -> bool:
    if not must_match:
        return True
    return all(payload.get(key) == value for key, value in must_match.items())
