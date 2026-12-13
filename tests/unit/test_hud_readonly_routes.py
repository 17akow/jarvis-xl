"""Phase 7's four read-only HUD surfaces: enriched ``GET /health`` plus the
three brand-new endpoints (``/api/v1/memory/recent``,
``/api/v1/knowledge/summary``, ``/api/v1/audit/recent``).

THE ONE INVARIANT under test: these routes SHOW state, they never create
it. Every test here either (a) proves the data returned is REAL -- never a
fabricated "healthy"/zero when the underlying manager says otherwise -- or
(b) proves the route is read-only and cannot reach a privileged/governed
action (no tool invocation, no approval, no write). Real managers are used
throughout (DatabaseManager/MemoryManager/KnowledgeManager + AuditLog),
never mocks, per this repo's existing test convention
(tests/fixtures/memory_harness.py, knowledge_harness.py).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.fixtures.knowledge_harness import KnowledgeStack
from tests.fixtures.knowledge_harness import open_stack as open_knowledge_stack
from tests.fixtures.memory_harness import MemoryStack, provenance
from tests.fixtures.memory_harness import open_stack as open_memory_stack

from backend.api.routes import (
    build_audit_router,
    build_health_router,
    build_knowledge_summary_router,
    build_memory_router,
)
from backend.core.interfaces import IManager
from backend.core.logging import register_secret
from backend.security.audit import AuditEntry, AuditLog


class _StubManager(IManager):
    """A minimal IManager double so /health's manager-enrichment logic can
    be exercised without spinning up a real subsystem for every status
    value -- the real managers' own health() implementations are already
    covered by their own phase's tests (e.g. test_knowledge_manager.py).
    """

    def __init__(self, status: str) -> None:
        self._status = status

    async def initialize(self) -> None:
        raise NotImplementedError

    async def shutdown(self) -> None:
        raise NotImplementedError

    async def health(self) -> dict[str, object]:
        return {"status": self._status}

    async def reload(self) -> None:
        raise NotImplementedError

    async def status(self) -> dict[str, object]:
        raise NotImplementedError


@pytest.fixture
async def memory_stack(tmp_path: Path) -> AsyncIterator[MemoryStack]:
    stack = await open_memory_stack(tmp_path)
    try:
        yield stack
    finally:
        await stack.close()


@pytest.fixture
async def knowledge_stack(tmp_path: Path) -> AsyncIterator[KnowledgeStack]:
    stack = await open_knowledge_stack(tmp_path)
    try:
        yield stack
    finally:
        await stack.close()


class TestHealthNeverFakesManagerStatus:
    def test_a_degraded_manager_is_reported_degraded_not_healthy(self) -> None:
        app = FastAPI()
        managers = {"voice": _StubManager("unhealthy"), "workflow": _StubManager("healthy")}
        app.include_router(build_health_router({}, managers))
        client = TestClient(app)

        body = client.get("/health").json()["data"]

        assert body["managers"] == {"voice": "unhealthy", "workflow": "healthy"}
        assert body["status"] == "degraded"

    def test_all_healthy_managers_report_overall_healthy(self) -> None:
        app = FastAPI()
        app.include_router(build_health_router({}, {"database": _StubManager("healthy")}))
        client = TestClient(app)

        body = client.get("/health").json()["data"]

        assert body["status"] == "healthy"

    def test_a_manager_absent_from_the_wiring_is_simply_omitted_not_faked(self) -> None:
        app = FastAPI()
        app.include_router(build_health_router({}, None))
        client = TestClient(app)

        body = client.get("/health").json()["data"]

        assert body["managers"] == {}


class TestMemoryRecentIsRealData:
    async def test_a_fresh_database_returns_an_honest_empty_list(
        self, memory_stack: MemoryStack
    ) -> None:
        app = FastAPI()
        app.include_router(build_memory_router(memory_stack.memory))
        client = TestClient(app)

        body = client.get("/api/v1/memory/recent").json()["data"]

        assert body["facts"] == []

    async def test_a_remembered_fact_appears_verbatim_not_fabricated(
        self, memory_stack: MemoryStack
    ) -> None:
        await memory_stack.memory.remember(
            subject="owner.favorite_color",
            value="blue",
            provenance=provenance(supporting_text="the owner said their favorite color is blue"),
        )
        app = FastAPI()
        app.include_router(build_memory_router(memory_stack.memory))
        client = TestClient(app)

        body = client.get("/api/v1/memory/recent").json()["data"]

        assert len(body["facts"]) == 1
        assert body["facts"][0]["subject"] == "owner.favorite_color"
        assert body["facts"][0]["value"] == "blue"


class TestKnowledgeSummaryIsRealData:
    async def test_a_fresh_database_reports_real_zero_counts(
        self, knowledge_stack: KnowledgeStack
    ) -> None:
        app = FastAPI()
        app.include_router(build_knowledge_summary_router(knowledge_stack.knowledge))
        client = TestClient(app)

        body = client.get("/api/v1/knowledge/summary").json()["data"]

        assert body == {
            "total_documents": 0,
            "total_chunks": 0,
            "pending_embeddings": 0,
            "status": "healthy",
        }

    async def test_an_indexed_document_shows_up_in_real_counts(
        self, knowledge_stack: KnowledgeStack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vault_root = tmp_path / "vault"
        vault_root.mkdir()
        (vault_root / "note.md").write_text("# Note\nSome real content to chunk and index.")
        monkeypatch.setattr(
            "backend.security.vaults.VAULT_REGISTRY", {"vault": vault_root}, raising=True
        )
        await knowledge_stack.knowledge.index_vault("vault")

        app = FastAPI()
        app.include_router(build_knowledge_summary_router(knowledge_stack.knowledge))
        client = TestClient(app)

        body = client.get("/api/v1/knowledge/summary").json()["data"]

        assert body["total_documents"] == 1
        assert body["total_chunks"] >= 1


class TestAuditRecentIsRealDataAndReadOnly:
    def _entry(self, **overrides: object) -> AuditEntry:
        base: dict[str, object] = {
            "tool": "filesystem_read",
            "operation": "read",
            "decision": "allow",
            "outcome": "success",
            "target": "/ws/a.txt",
            "reason": "L0_read_only is auto-approved",
            "duration_ms": 1.5,
        }
        base.update(overrides)
        return AuditEntry(**base)  # type: ignore[arg-type]

    def test_a_fresh_log_returns_an_honest_empty_list(self, tmp_path: Path) -> None:
        app = FastAPI()
        app.include_router(build_audit_router(tmp_path / "audit.log"))
        client = TestClient(app)

        body = client.get("/api/v1/audit/recent").json()["data"]

        assert body["entries"] == []

    def test_a_real_recorded_entry_appears_with_no_hash_chain_fields(self, tmp_path: Path) -> None:
        audit_path = tmp_path / "audit.log"
        AuditLog(audit_path).record(self._entry(operation="write", target="/ws/secret.txt"))

        app = FastAPI()
        app.include_router(build_audit_router(audit_path))
        client = TestClient(app)

        entries = client.get("/api/v1/audit/recent").json()["data"]["entries"]

        assert len(entries) == 1
        assert entries[0]["operation"] == "write"
        assert entries[0]["target"] == "/ws/secret.txt"
        assert "entry_hash" not in entries[0]
        assert "prev_hash" not in entries[0]

    def test_a_registered_secret_stays_redacted_through_the_read_route(
        self, tmp_path: Path
    ) -> None:
        """AuditLog.record() already redacts every ``register_secret()``-ed
        value at write time (SECURITY.md §19, backend/core/logging.py) --
        this proves the read route doesn't somehow surface anything
        write-time redaction masked.
        """
        register_secret("sk-realsecretvalue1234567890")
        audit_path = tmp_path / "audit.log"
        AuditLog(audit_path).record(
            self._entry(reason="used API key sk-realsecretvalue1234567890 to authenticate")
        )

        app = FastAPI()
        app.include_router(build_audit_router(audit_path))
        client = TestClient(app)

        entries = client.get("/api/v1/audit/recent").json()["data"]["entries"]

        assert "sk-realsecretvalue1234567890" not in entries[0]["reason"]

    def test_limit_is_bounded_between_1_and_100(self, tmp_path: Path) -> None:
        audit_path = tmp_path / "audit.log"
        log = AuditLog(audit_path)
        for i in range(150):
            log.record(self._entry(target=f"/ws/f{i}.txt"))

        app = FastAPI()
        app.include_router(build_audit_router(audit_path))
        client = TestClient(app)

        over_limit = client.get("/api/v1/audit/recent?limit=1000").json()["data"]["entries"]
        under_limit = client.get("/api/v1/audit/recent?limit=0").json()["data"]["entries"]

        assert len(over_limit) == 100
        assert len(under_limit) == 1


class TestNewRoutersExposeNoWriteMethods:
    """Structural proof for THE ONE INVARIANT: every route these three new
    Phase 7 routers register is a GET -- no POST/PUT/DELETE/PATCH, so
    there is no way to reach a privileged action or bypass governance
    through them. A tool call or an approval can ONLY happen through the
    pre-existing /ws and /tool paths, unchanged by this phase.
    """

    @pytest.mark.parametrize(
        "router_factory,args",
        [
            (build_memory_router, (object(),)),
            (build_knowledge_summary_router, (object(),)),
            (build_audit_router, (Path("/tmp/unused-audit.log"),)),
        ],
    )
    def test_router_only_defines_get_routes(self, router_factory: object, args: tuple) -> None:
        router = router_factory(*args)  # type: ignore[operator]
        methods = {method for route in router.routes for method in route.methods}  # type: ignore[attr-defined]
        assert methods == {"GET"}

    def test_health_router_only_defines_get_routes(self) -> None:
        router = build_health_router({}, None)
        methods = {method for route in router.routes for method in route.methods}  # type: ignore[attr-defined]
        assert methods == {"GET"}
