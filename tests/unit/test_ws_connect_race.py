"""Live-found bug: React StrictMode's dev-mode double-invoked connect
effect opens two WS connections in rapid succession; the first is closed
by the client while the server is still sending the initial
SessionMessage. asyncio raises RuntimeError for a write to an
already-closed transport -- not WebSocketDisconnect -- and before this
fix that propagated as an unhandled exception out of the WS route
(visible in the live server log). A real network drop mid-send hits the
exact same path, so this is defense in depth, not just a StrictMode
workaround.

Reproduces the EXACT reported exception deterministically (fault
injection on the first _send call) rather than relying on winning an
unreliable network-timing race -- see this phase's design report for a
separate, live 10-iteration reproduction against a real running server
that additionally confirms the app keeps working end-to-end.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.fixtures.agent_harness import build_orchestrator, build_tool_manager
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.api import routes
from backend.api.routes import build_ws_router
from backend.core.interfaces import ILLMProvider
from backend.memory.conversation import InMemoryConversationMemory
from backend.services.budget import BudgetGuard


def _build_app(tmp_path: Path) -> FastAPI:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    audit_path = tmp_path / "audit.log"
    conversation = InMemoryConversationMemory()
    providers: dict[str, ILLMProvider] = {}
    budgets: dict[str, BudgetGuard] = {}

    app = FastAPI()
    app.include_router(
        build_ws_router(
            providers,
            budgets,
            conversation,
            conversation,
            build_tool_manager(workspace, audit_path),
            build_orchestrator(workspace, audit_path),
            FakeVoiceManager(),
        )
    )
    return app


class TestClosedTransportMidSendIsHandled:
    def test_a_send_failure_on_the_initial_session_message_is_caught_and_logged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The exact reported shape: the very first _send (the SessionMessage,
        before the client has sent anything) raises RuntimeError -- must not
        propagate as an unhandled exception out of the WS route.
        """

        async def _raise_closed_transport(websocket: object, message: object) -> None:
            raise RuntimeError(
                "unable to perform operation on <TCPTransport closed=True>; "
                "the handler is closed"
            )

        monkeypatch.setattr(routes, "_send", _raise_closed_transport)
        app = _build_app(tmp_path)

        # Entering/exiting must not raise -- that's the whole bug: this used
        # to propagate as an unhandled exception.
        with (
            caplog.at_level(logging.WARNING, logger="backend.api.routes"),
            TestClient(app).websocket_connect("/ws"),
        ):
            pass

        events = [r for r in caplog.records if getattr(r, "event", None) == "WsTransportClosed"]
        assert len(events) == 1
        assert "closed" in caplog.records[0].getMessage().lower()

    def test_a_send_failure_mid_conversation_is_also_caught(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Defense in depth, not just the connect-time race: a real network
        drop could just as easily hit this mid-turn, on any _send call, not
        only the very first one.
        """
        real_send = routes._send
        call_count = 0

        async def _fail_second_call(websocket: object, message: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError(
                    "unable to perform operation on <TCPTransport closed=True>; "
                    "the handler is closed"
                )
            await real_send(websocket, message)  # type: ignore[arg-type]

        monkeypatch.setattr(routes, "_send", _fail_second_call)
        app = _build_app(tmp_path)

        with (
            caplog.at_level(logging.WARNING, logger="backend.api.routes"),
            TestClient(app).websocket_connect("/ws") as websocket,
        ):
            # The first _send (SessionMessage) succeeds; sending an invalid
            # message triggers a SECOND _send (the error reply), which is
            # the one rigged to fail above.
            websocket.send_text("not valid json")

        events = [r for r in caplog.records if getattr(r, "event", None) == "WsTransportClosed"]
        assert len(events) == 1

    def test_a_genuine_client_disconnect_is_still_handled_the_original_way(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Unchanged existing behavior: an ordinary disconnect (no send
        failure at all) still logs the original WsDisconnected event, not
        the new one -- this fix adds a case, it doesn't change this one.
        """
        app = _build_app(tmp_path)

        with (
            caplog.at_level(logging.INFO, logger="backend.api.routes"),
            TestClient(app).websocket_connect("/ws"),
        ):
            pass

        events = [r for r in caplog.records if getattr(r, "event", None) == "WsDisconnected"]
        assert len(events) == 1
        transport_events = [
            r for r in caplog.records if getattr(r, "event", None) == "WsTransportClosed"
        ]
        assert transport_events == []
