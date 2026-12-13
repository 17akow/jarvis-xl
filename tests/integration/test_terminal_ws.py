"""Terminal end-to-end over the real /ws app (Phase 2B2, Task 5/5b):
governance from a client message through routes -> Tool Manager -> command
policy -> sandbox -> audit, against a temp workspace so real processes run
safely. Also proves approval binding over the wire (wrong id can't
approve).
"""

from __future__ import annotations

import json
import subprocess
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
from backend.security.audit import AuditLog, verify_audit_chain
from backend.tools.terminal import TerminalTool


@contextmanager
def _connect(client: TestClient):  # type: ignore[no-untyped-def]
    """Connect and consume the leading Phase-3 ``session`` frame."""
    with client.websocket_connect("/ws") as ws:
        first = json.loads(ws.receive_text())
        assert first["type"] == "session"
        yield ws


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "README.md").write_text("hello", encoding="utf-8")
    (ws / ".env").write_text("SECRET=shh", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    monkeypatch.setattr("backend.security.workspaces.PROJECT_REGISTRY", {"proj": ws}, raising=True)
    return ws


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit.log"


@pytest.fixture
def client(workspace: Path, audit_path: Path) -> Iterator[TestClient]:
    tm = ToolManager(tools={"terminal": TerminalTool()}, audit_log=AuditLog(audit_path))
    app = create_app(
        providers={"gemini": FakeProvider(), "claude": FakeProvider()},  # type: ignore[dict-item]
        tool_manager=tm,
        conversation_memory=InMemoryConversationMemory(),
        voice_manager=FakeVoiceManager(),  # skip the real STT model load
    )
    with TestClient(app) as test_client:
        yield test_client


def _cmd(command: str) -> str:
    inner = json.dumps(
        {
            "tool": "terminal",
            "operation": "run",
            "arguments": {"workspace": "proj", "command": command},
        }
    )
    return json.dumps({"type": "chat", "data": {"message": f"/tool {inner}"}})


def _audit(audit_path: Path) -> list[dict]:
    return (
        [json.loads(line) for line in audit_path.read_text().splitlines()]
        if audit_path.exists()
        else []
    )


class TestReadOnlyRuns:
    def test_git_status_runs_without_prompt(self, client: TestClient, audit_path: Path) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd("git status"))
            msg = json.loads(ws.receive_text())
        assert msg["type"] == "tool_result"
        assert msg["data"]["envelope"]["status"] == "success"
        assert _audit(audit_path)[-1]["decision"] == "allow"


class TestRefusedOutright:
    def test_push_main_refused_no_approval(self, client: TestClient, audit_path: Path) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd("git push origin main"))
            msg = json.loads(ws.receive_text())
        assert msg["type"] == "tool_result"  # NOT approval_request
        assert msg["data"]["envelope"]["status"] == "error"
        assert _audit(audit_path)[-1]["decision"] == "blocked"

    def test_non_allowlisted_refused(self, client: TestClient) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd("curl http://example.com"))
            msg = json.loads(ws.receive_text())
        assert msg["data"]["envelope"]["status"] == "error"

    def test_cat_env_refused(self, client: TestClient, audit_path: Path) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd("cat .env"))
            msg = json.loads(ws.receive_text())
        assert msg["data"]["envelope"]["status"] == "error"
        assert _audit(audit_path)[-1]["decision"] == "blocked"

    def test_shell_injection_refused(self, client: TestClient) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd("ls ; rm -rf x"))
            msg = json.loads(ws.receive_text())
        assert msg["data"]["envelope"]["status"] == "error"


class TestApprovalBindingOverWire:
    def test_approved_with_correct_id_runs(self, client: TestClient) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd('python3 -c "print(42)"'))  # L2 -> approval
            approval = json.loads(ws.receive_text())
            assert approval["type"] == "approval_request"
            ws.send_text(
                json.dumps(
                    {
                        "type": "approval_response",
                        "data": {"approved": True, "request_id": approval["data"]["request_id"]},
                    }
                )
            )
            result = json.loads(ws.receive_text())
        assert result["data"]["envelope"]["status"] == "success"
        assert result["data"]["envelope"]["result"]["stdout"].strip() == "42"

    def test_wrong_id_cannot_approve(self, client: TestClient) -> None:
        with _connect(client) as ws:
            ws.send_text(_cmd('python3 -c "print(42)"'))
            approval = json.loads(ws.receive_text())
            assert approval["type"] == "approval_request"
            # Reply with a wrong request_id -> must be treated as no-answer.
            ws.send_text(
                json.dumps(
                    {
                        "type": "approval_response",
                        "data": {"approved": True, "request_id": "not-the-right-id"},
                    }
                )
            )
            result = json.loads(ws.receive_text())
        assert result["data"]["envelope"]["status"] == "error"  # command did NOT run


class TestAuditChainIntactAfterActivity:
    def test_chain_verifies_after_a_mix_of_operations(
        self, client: TestClient, audit_path: Path
    ) -> None:
        with _connect(client) as ws:
            for command in ("git status", "curl http://x", "cat .env"):
                ws.send_text(_cmd(command))
                json.loads(ws.receive_text())
        assert verify_audit_chain(audit_path).intact is True
