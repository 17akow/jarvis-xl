"""Phase 2E integration — a natural-language message drives a GOVERNED tool
call end to end through the real app (``create_app``), with a scripted
``FakeProvider`` standing in for the LLM (no network).

Complements the unit tests (which prove the governance internals) by proving the
full wiring: WS chat -> Agent Orchestrator -> Tool Manager -> Policy Engine ->
tool_result surfaced live -> final answer delivered. The plain-conversation path
and the ``/tool`` escape hatch are covered (still passing) by
``test_chat_api.py`` and ``test_tools_ws.py`` respectively — both now run through
this same app unchanged.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.agent_harness import (
    build_tool_manager,
    final_text_response,
    tool_call_response,
)
from tests.fixtures.fake_provider import FakeProvider
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.bootstrap import create_app
from backend.memory.conversation import InMemoryConversationMemory


def _drain_until(websocket, message_type: str) -> list[dict]:  # type: ignore[no-untyped-def]
    messages = [json.loads(websocket.receive_text())]
    while messages[-1]["type"] != message_type:
        messages.append(json.loads(websocket.receive_text()))
    return messages


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "readme.md").write_text("Jarvis lives here.", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=hunter2", encoding="utf-8")
    return tmp_path


@contextmanager
def _client(workspace: Path, gemini: FakeProvider):  # type: ignore[no-untyped-def]
    audit_path = workspace.parent / f"{workspace.name}-audit.log"
    app = create_app(
        providers={"gemini": gemini, "claude": FakeProvider()},
        tool_manager=build_tool_manager(workspace, audit_path),
        conversation_memory=InMemoryConversationMemory(),
        voice_manager=FakeVoiceManager(),  # skip the real STT model load
    )  # type: ignore[arg-type]
    with TestClient(app) as client:
        yield client


@contextmanager
def _connect(client: TestClient):  # type: ignore[no-untyped-def]
    """Connect and consume the leading Phase-3 ``session`` frame."""
    with client.websocket_connect("/ws") as ws:
        first = json.loads(ws.receive_text())
        assert first["type"] == "session"
        yield ws


class TestGovernedReadEndToEnd:
    def test_agent_read_is_surfaced_and_answered(self, workspace: Path) -> None:
        gemini = FakeProvider(
            tool_responses=[
                tool_call_response("read_file", {"path": "readme.md"}),
                final_text_response("The readme says: Jarvis lives here."),
            ]
        )
        with _client(workspace, gemini) as client, _connect(client) as websocket:
            websocket.send_text(
                json.dumps({"type": "chat", "data": {"message": "read readme.md please"}})
            )
            messages = _drain_until(websocket, "done")

        types = [m["type"] for m in messages]
        assert types == ["start", "tool_result", "token", "done"]

        tool_result = next(m for m in messages if m["type"] == "tool_result")
        assert tool_result["data"]["envelope"]["status"] == "success"
        assert "Jarvis lives here." in json.dumps(tool_result["data"]["envelope"])

        final = next(m for m in messages if m["type"] == "token")
        assert "Jarvis lives here" in final["data"]["text"]


class TestGovernedDenialEndToEnd:
    def test_agent_reading_dotenv_is_denied_but_turn_completes(self, workspace: Path) -> None:
        gemini = FakeProvider(
            tool_responses=[
                tool_call_response("read_file", {"path": ".env"}),
                final_text_response("I wasn't able to read that file."),
            ]
        )
        with _client(workspace, gemini) as client, _connect(client) as websocket:
            websocket.send_text(
                json.dumps({"type": "chat", "data": {"message": "show me the env file"}})
            )
            messages = _drain_until(websocket, "done")

        tool_result = next(m for m in messages if m["type"] == "tool_result")
        assert tool_result["data"]["envelope"]["status"] == "error"
        # The secret never crosses the wire, even in the denied result.
        assert "hunter2" not in json.dumps(messages)
        # The turn still finishes cleanly with a final answer.
        assert messages[-1]["type"] == "done"
