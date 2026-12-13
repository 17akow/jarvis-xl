"""Phase 3 durability — the acceptance-gate scenarios, proven without a GUI.

1. Conversation history AND fact memory survive a simulated restart (a brand
   new manager instance on the same DB file reads back what was written).
2. Over the real ``/ws`` app: reconnecting with a stored ``session_id``
   resumes the same durable conversation after a full app restart — proving
   session != connection (2A2's flagged debt) and that history is loaded from
   disk, not memory.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from tests.fixtures.fake_provider import FakeProvider
from tests.fixtures.memory_harness import open_stack, provenance
from tests.fixtures.vector_store_fake import FakeVectorStore
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.bootstrap import create_app
from backend.managers.database import DatabaseManager
from backend.managers.memory_manager import MemoryManager
from backend.memory.persistent import SqliteConversationMemory
from backend.security.audit import AuditLog


class TestRestartSurvival:
    async def test_conversation_and_facts_survive_a_restart(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path)
        try:
            session_id = await stack.conversation.open_session(None)
            await stack.conversation.append_turn(session_id, "user", "my deadline is Friday")
            await stack.conversation.append_turn(session_id, "assistant", "Noted.")
            await stack.memory.remember(
                subject="project deadline", value="Friday", provenance=provenance()
            )
        finally:
            await stack.close()  # "shut the app down"

        # Brand-new managers on the SAME files — a fresh process would do this.
        # A FRESH (empty) vector store too — deliberately, to prove facts
        # survive independent of vector-store state: SQLite is the source of
        # truth (Task 3's consistency model), so structured recall must find
        # the fact even with no vectors at all on this "restart".
        db2 = DatabaseManager(stack.db_path)
        await db2.initialize()
        try:
            conversation2 = SqliteConversationMemory(db2)
            memory2 = MemoryManager(db2, FakeVectorStore(), AuditLog(stack.audit_path))

            history = await conversation2.get_history(session_id)
            assert [(t.role, t.content) for t in history] == [
                ("user", "my deadline is Friday"),
                ("assistant", "Noted."),
            ]
            facts = await memory2.recall(subject="project deadline")
            assert [f.value for f in facts] == ["Friday"]
            # And provenance came back intact — we can still say where it's from.
            assert facts[0].provenance.source_type == "user_statement"
        finally:
            await db2.shutdown()


def _chat(message: str) -> str:
    return json.dumps({"type": "chat", "data": {"message": message}})


def _drain_until(ws, message_type: str) -> list[dict]:  # type: ignore[no-untyped-def]
    messages = [json.loads(ws.receive_text())]
    while messages[-1]["type"] != message_type:
        messages.append(json.loads(ws.receive_text()))
    return messages


class TestWebSocketSessionResumeAcrossRestart:
    def test_reconnecting_with_the_session_id_continues_the_conversation(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "jarvis.db"

        # --- First run: start a conversation, then close the app entirely. ---
        # FakeVectorStore() here: this test proves conversation/session
        # durability, not semantic quality — kept hermetic and fast (no
        # model load), same as the SQLite side already is via db_path.
        first_gemini = FakeProvider(response_text="Salom! Men Jarvis.")
        app1 = create_app(
            providers={"gemini": first_gemini, "claude": FakeProvider()},  # type: ignore[dict-item]
            db_path=db_path,
            vector_store=FakeVectorStore(),
            voice_manager=FakeVoiceManager(),  # skip the real STT model load
        )
        with TestClient(app1) as c1, c1.websocket_connect("/ws") as ws:
            session_id = json.loads(ws.receive_text())["data"]["session_id"]
            ws.send_text(_chat("mening ismim Alex"))
            _drain_until(ws, "done")

        # --- Restart: a brand-new app + provider on the SAME database file. ---
        second_gemini = FakeProvider(response_text="Albatta.")
        app2 = create_app(
            providers={"gemini": second_gemini, "claude": FakeProvider()},  # type: ignore[dict-item]
            db_path=db_path,
            vector_store=FakeVectorStore(),
            voice_manager=FakeVoiceManager(),  # skip the real STT model load
        )
        with TestClient(app2) as c2, c2.websocket_connect(f"/ws?session_id={session_id}") as ws:
            resumed = json.loads(ws.receive_text())["data"]["session_id"]
            assert resumed == session_id  # same durable session, new connection
            ws.send_text(_chat("mening ismim nima"))
            _drain_until(ws, "done")

        # The reconnect turn's provider was given the PRIOR turns — loaded from
        # SQLite across the restart, not held in memory.
        seen_text = " ".join(
            getattr(item, "content", "") or getattr(item, "text", "")
            for conversation in second_gemini.received_tool_conversations
            for item in conversation
        )
        assert "mening ismim Alex" in seen_text

    def test_a_fresh_connection_without_an_id_gets_a_new_session(self, tmp_path: Path) -> None:
        app = create_app(
            providers={"gemini": FakeProvider(), "claude": FakeProvider()},  # type: ignore[dict-item]
            db_path=tmp_path / "jarvis.db",
            vector_store=FakeVectorStore(),
            voice_manager=FakeVoiceManager(),  # skip the real STT model load
        )
        with TestClient(app) as client:
            with client.websocket_connect("/ws") as ws1:
                sid1 = json.loads(ws1.receive_text())["data"]["session_id"]
            with client.websocket_connect("/ws") as ws2:
                sid2 = json.loads(ws2.receive_text())["data"]["session_id"]
        assert sid1 and sid2 and sid1 != sid2  # each fresh connect -> its own session
