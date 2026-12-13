"""End-to-end tool governance over the real ``/ws`` app (Phase 2B,
Task 8/8b). Exercises the full lifecycle through the actual routes,
Tool Manager, Policy Engine, blocklist, approval primitive, and audit
log — everything except the LLM (fake providers) — against a temp
workspace so real files are created/deleted safely.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.fake_provider import FakeProvider
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.bootstrap import create_app
from backend.managers.tool_manager import ToolManager
from backend.memory.conversation import InMemoryConversationMemory
from backend.security.audit import AuditLog
from backend.security.blocklist import PathValidator
from backend.tools.filesystem import FilesystemReadTool, FilesystemWriteTool


@contextmanager
def _connect(client: TestClient):  # type: ignore[no-untyped-def]
    """Connect and consume the leading ``session`` frame (Phase 3 sends a
    durable session id on connect), so tests see only the frames they assert.
    """
    with client.websocket_connect("/ws") as ws:
        first = json.loads(ws.receive_text())
        assert first["type"] == "session"
        yield ws


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_text("hello from the workspace", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=shhh", encoding="utf-8")
    return tmp_path


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-audit.log"


@pytest.fixture
def tool_manager(workspace: Path, audit_path: Path) -> ToolManager:
    validator = PathValidator(allowed_roots=(workspace,), base_dir=workspace)
    tools = {t.name: t for t in (FilesystemReadTool(validator), FilesystemWriteTool(validator))}
    return ToolManager(tools=tools, audit_log=AuditLog(audit_path))


@pytest.fixture
def client(tool_manager: ToolManager) -> Iterator[TestClient]:
    app = create_app(
        providers={"gemini": FakeProvider(), "claude": FakeProvider()},  # type: ignore[dict-item]
        tool_manager=tool_manager,
        conversation_memory=InMemoryConversationMemory(),
        voice_manager=FakeVoiceManager(),  # skip the real STT model load
    )
    with TestClient(app) as test_client:
        yield test_client


def _tool_cmd(tool: str, operation: str, **arguments: object) -> str:
    command = json.dumps({"tool": tool, "operation": operation, "arguments": arguments})
    return json.dumps({"type": "chat", "data": {"message": f"/tool {command}"}})


def _audit(audit_path: Path) -> list[dict[str, object]]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text().splitlines()]


def _answer_approval(ws, approval: dict, approved: bool) -> None:  # type: ignore[no-untyped-def]
    # 2B2: the response must echo the request's id (binding, Task 0B).
    ws.send_text(
        json.dumps(
            {
                "type": "approval_response",
                "data": {"approved": approved, "request_id": approval["data"]["request_id"]},
            }
        )
    )


class TestReadNoApproval:
    def test_read_allowed_file_succeeds_without_prompt(
        self, client: TestClient, audit_path: Path
    ) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_read", "read", path="a.txt"))
            msg = json.loads(ws.receive_text())

        assert msg["type"] == "tool_result"
        assert msg["data"]["envelope"]["status"] == "success"
        assert "hello from the workspace" in msg["data"]["envelope"]["result"]["content"]
        assert _audit(audit_path)[-1]["decision"] == "allow"


class TestDeleteApproval:
    def test_delete_approved_deletes_and_audits(
        self, client: TestClient, workspace: Path, audit_path: Path
    ) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_write", "delete", path="a.txt"))
            approval = json.loads(ws.receive_text())
            assert approval["type"] == "approval_request"
            assert approval["data"]["kind"] == "tool_execution"
            assert "filesystem_write" in approval["data"]["title"]

            _answer_approval(ws, approval, True)
            result = json.loads(ws.receive_text())

        assert result["data"]["envelope"]["status"] == "success"
        assert not (workspace / "a.txt").exists()
        assert _audit(audit_path)[-1]["decision"] == "approved"

    def test_delete_denied_keeps_file_and_audits(
        self, client: TestClient, workspace: Path, audit_path: Path
    ) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_write", "delete", path="a.txt"))
            approval = json.loads(ws.receive_text())
            assert approval["type"] == "approval_request"
            _answer_approval(ws, approval, False)
            result = json.loads(ws.receive_text())

        assert result["data"]["envelope"]["status"] == "error"
        assert (workspace / "a.txt").exists()  # NOT deleted
        assert _audit(audit_path)[-1]["decision"] == "denied"


class TestBlocklistRefusedOutright:
    def test_reading_env_is_refused_with_no_approval_offered(
        self, client: TestClient, audit_path: Path
    ) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_read", "read", path=".env"))
            msg = json.loads(ws.receive_text())

        # The very first message back is the refusal — never an approval_request.
        assert msg["type"] == "tool_result"
        assert msg["data"]["envelope"]["status"] == "error"
        assert msg["data"]["envelope"]["error"]["type"] == "PermissionError"
        record = _audit(audit_path)[-1]
        assert record["decision"] == "blocked"
        assert record["outcome"] == "refused"

    def test_path_traversal_is_refused(self, client: TestClient, audit_path: Path) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_read", "read", path="../../etc/passwd"))
            msg = json.loads(ws.receive_text())

        assert msg["data"]["envelope"]["status"] == "error"
        assert _audit(audit_path)[-1]["decision"] == "blocked"

    def test_env_secret_never_appears_in_audit(self, client: TestClient, audit_path: Path) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_read", "read", path=".env"))
            json.loads(ws.receive_text())
        # The blocked read never opened the file, but double-check the raw
        # audit text carries no secret content and no approval was logged.
        assert "shhh" not in audit_path.read_text()


class TestApprovalFailureModes:
    def test_timeout_denies_and_tool_does_not_run(
        self, client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("backend.api.routes._APPROVAL_TIMEOUT_SECONDS", 0.05)
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_write", "delete", path="a.txt"))
            assert json.loads(ws.receive_text())["type"] == "approval_request"
            # Do not answer — let it time out. Fail secure => not run.
            result = json.loads(ws.receive_text())

        assert result["data"]["envelope"]["status"] == "error"
        assert (workspace / "a.txt").exists()

    def test_malformed_response_denies(self, client: TestClient, workspace: Path) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_write", "delete", path="a.txt"))
            assert json.loads(ws.receive_text())["type"] == "approval_request"
            ws.send_text("garbage not an approval response")
            result = json.loads(ws.receive_text())

        assert result["data"]["envelope"]["status"] == "error"
        assert (workspace / "a.txt").exists()

    def test_disconnect_mid_approval_leaves_file_intact(
        self, client: TestClient, workspace: Path
    ) -> None:
        with _connect(client) as ws:
            ws.send_text(_tool_cmd("filesystem_write", "delete", path="a.txt"))
            assert json.loads(ws.receive_text())["type"] == "approval_request"
            # Exit the context here -> disconnect while awaiting approval.
        assert (workspace / "a.txt").exists()


class TestMalformedToolCommand:
    def test_bad_json_after_tool_prefix_is_invalid_message(self, client: TestClient) -> None:
        with _connect(client) as ws:
            ws.send_text(json.dumps({"type": "chat", "data": {"message": "/tool not-json"}}))
            msg = json.loads(ws.receive_text())
        assert msg["type"] == "error"
        assert msg["data"]["code"] == "INVALID_MESSAGE"


class TestApprovalPrimitiveIsShared:
    """Task 8 explicit requirement: the SAME approval primitive serves
    BOTH the provider-switch and the tool approval. Patching the single
    ``request_approval`` name in routes affects both flows — proving one
    mechanism, two callers.
    """

    def test_one_primitive_serves_both_callers(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kinds_seen: list[str] = []

        async def spy(_ws: object, request: object, *, timeout_seconds: float) -> str:
            kinds_seen.append(request.data.kind)  # type: ignore[attr-defined]
            return "approved"

        monkeypatch.setattr("backend.api.routes.request_approval", spy)

        with _connect(client) as ws:
            # Provider-switch path (coding message triggers the router).
            ws.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            msg = json.loads(ws.receive_text())
            while msg["type"] != "done":
                msg = json.loads(ws.receive_text())

            # Tool path (L2 delete).
            ws.send_text(_tool_cmd("filesystem_write", "delete", path="a.txt"))
            msg = json.loads(ws.receive_text())
            while msg["type"] != "tool_result":
                msg = json.loads(ws.receive_text())

        assert "provider_switch" in kinds_seen
        assert "tool_execution" in kinds_seen
