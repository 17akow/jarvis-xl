"""Integration tests: FastAPI TestClient hitting the real app, wired
with two ``FakeProvider`` instances (no network — see
``tests/fixtures/fake_provider.py``). Exercises the real
``backend.bootstrap._app()`` wiring end to end — middleware,
error handlers, routers, per-provider budget guards, conversation
memory, the router, and the full approval protocol — everything except
the actual network calls, which are exactly the boundary
``tests/integration/test_gemini_live.py`` / ``test_anthropic_live.py``
cover separately (skipped by default; need real keys).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.fixtures.fake_provider import FakeProvider
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.bootstrap import create_app
from backend.core.llm_exceptions import LLMRateLimitError
from backend.memory.conversation import InMemoryConversationMemory
from backend.services.budget import PROVIDER_LIMITS

_CLAUDE_LIMITS = PROVIDER_LIMITS["claude"]


def _app(*, providers: dict[str, FakeProvider]) -> FastAPI:
    """create_app wired hermetically for chat tests: fake providers and the
    in-memory conversation store (no database, no default-path writes). The
    SAME chat path runs against this and the SQLite store — proof the Phase 3
    persistence swap is a drop-in (behavior unchanged).
    """
    return create_app(
        providers=providers,  # type: ignore[arg-type]
        conversation_memory=InMemoryConversationMemory(),
        voice_manager=FakeVoiceManager(),  # skip the real STT model load
    )


@contextmanager
def _connect(client: TestClient):  # type: ignore[no-untyped-def]
    """Connect and consume the leading Phase-3 ``session`` frame."""
    with client.websocket_connect("/ws") as ws:
        first = json.loads(ws.receive_text())
        assert first["type"] == "session"
        yield ws


@pytest.fixture
def gemini_provider() -> FakeProvider:
    return FakeProvider(response_text="salom, men Jarvis", input_tokens=3, output_tokens=5)


@pytest.fixture
def claude_provider() -> FakeProvider:
    return FakeProvider(response_text="Claude's answer", input_tokens=4, output_tokens=6)


@pytest.fixture
def providers(
    gemini_provider: FakeProvider, claude_provider: FakeProvider
) -> dict[str, FakeProvider]:
    return {"gemini": gemini_provider, "claude": claude_provider}


@pytest.fixture
def client(providers: dict[str, FakeProvider]) -> Iterator[TestClient]:
    app = _app(providers=providers)  # type: ignore[arg-type]
    with TestClient(app) as test_client:
        yield test_client


def _drain_until(websocket, message_type: str) -> list[dict]:  # type: ignore[no-untyped-def]
    messages = [json.loads(websocket.receive_text())]
    while messages[-1]["type"] != message_type:
        messages.append(json.loads(websocket.receive_text()))
    return messages


def _answer_approval(websocket, approval: dict, approved: bool) -> None:  # type: ignore[no-untyped-def]
    # 2B2: the response must echo the request's id (binding, Task 0B).
    websocket.send_text(
        json.dumps(
            {
                "type": "approval_response",
                "data": {"approved": approved, "request_id": approval["data"]["request_id"]},
            }
        )
    )


class TestHealthEndpoint:
    def test_reports_both_providers(self, client: TestClient) -> None:
        response = client.get("/health")

        assert response.status_code == 200
        body = response.json()
        assert body["data"]["services"] == {
            "api": "healthy",
            "gemini": "healthy",
            "claude": "healthy",
        }


class TestGracefulDegradationOnInitializeFailure:
    """Found live: running the real app with only a Gemini key configured
    (no Anthropic key) used to crash the whole process at startup.
    Claude is optional and approval-gated by design -- a missing/failing
    provider must degrade, not take the app down.
    """

    def test_app_still_starts_when_one_provider_fails_to_initialize(self) -> None:
        claude = FakeProvider(raise_on_initialize=RuntimeError("no key configured"))
        app = _app(providers={"gemini": FakeProvider(), "claude": claude})  # type: ignore[arg-type]

        with TestClient(app) as client:  # must not raise
            response = client.get("/health")

        assert claude.initialize_called is True
        assert response.status_code == 200
        assert response.json()["data"]["services"]["claude"] == "unhealthy"
        assert response.json()["data"]["services"]["gemini"] == "healthy"
        assert response.json()["data"]["status"] == "degraded"

    def test_the_working_provider_is_unaffected(self) -> None:
        claude = FakeProvider(raise_on_initialize=RuntimeError("no key configured"))
        gemini = FakeProvider(response_text="still works")
        app = _app(providers={"gemini": gemini, "claude": claude})  # type: ignore[arg-type]

        with TestClient(app) as client:
            response = client.post("/api/v1/chat", json={"message": "salom"})

        assert response.status_code == 200
        assert response.json()["data"]["message"] == "still works"


class TestPostChatNeverRoutes:
    def test_post_always_uses_gemini_even_for_a_coding_message(
        self, client: TestClient, gemini_provider: FakeProvider, claude_provider: FakeProvider
    ) -> None:
        response = client.post("/api/v1/chat", json={"message": "explain this function's bug"})

        assert response.status_code == 200
        assert response.json()["data"]["message"] == "salom, men Jarvis"
        assert len(gemini_provider.received_messages) == 1
        assert len(claude_provider.received_messages) == 0


class TestRouterFiresOnlyForCodingMessages:
    def test_plain_greeting_gets_no_approval_request(self, client: TestClient) -> None:
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "salom"}}))
            messages = _drain_until(websocket, "done")

        assert [m["type"] for m in messages] == ["start", "token", "done"]
        assert messages[0]["data"]["notice"] is None
        assert messages[-1]["data"]["provider"] == "gemini"

    def test_coding_message_triggers_approval_request_with_readable_reason(
        self, client: TestClient
    ) -> None:
        with _connect(client) as websocket:
            websocket.send_text(
                json.dumps({"type": "chat", "data": {"message": "explain this function's bug"}})
            )
            approval = json.loads(websocket.receive_text())

        # 2B generalized ApprovalRequestData to serve both provider-switch
        # and tool approval: kind/title/reason/detail (was provider/
        # reason/message_preview).
        assert approval["type"] == "approval_request"
        assert approval["data"]["kind"] == "provider_switch"
        assert "claude" in approval["data"]["title"].lower()
        assert "bug" in approval["data"]["reason"] or "function" in approval["data"]["reason"]
        assert approval["data"]["detail"] == "explain this function's bug"


class TestApprovalOutcomes:
    def test_approved_uses_claude(
        self, client: TestClient, claude_provider: FakeProvider, gemini_provider: FakeProvider
    ) -> None:
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            approval = json.loads(websocket.receive_text())
            assert approval["type"] == "approval_request"

            _answer_approval(websocket, approval, True)
            messages = _drain_until(websocket, "done")

        assert messages[-1]["data"]["provider"] == "claude"
        assert (
            "".join(m["data"]["text"] for m in messages if m["type"] == "token")
            == "Claude's answer"
        )
        assert len(claude_provider.received_messages) == 1
        assert len(gemini_provider.received_messages) == 0

    def test_denied_uses_gemini_with_no_notice(self, client: TestClient) -> None:
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            approval = json.loads(websocket.receive_text())
            assert approval["type"] == "approval_request"

            _answer_approval(websocket, approval, False)
            start = json.loads(websocket.receive_text())
            messages = [start, *_drain_until(websocket, "done")]

        assert start["data"]["notice"] is None  # explicit denial doesn't need re-announcing
        assert messages[-1]["data"]["provider"] == "gemini"

    def test_malformed_response_is_treated_as_denial(self, client: TestClient) -> None:
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            assert json.loads(websocket.receive_text())["type"] == "approval_request"

            websocket.send_text("not a valid approval response")
            start = json.loads(websocket.receive_text())
            messages = [start, *_drain_until(websocket, "done")]

        assert messages[-1]["data"]["provider"] == "gemini"

    def test_timeout_falls_back_to_gemini_and_informs_the_user(
        self, providers: dict[str, FakeProvider], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("backend.api.routes._APPROVAL_TIMEOUT_SECONDS", 0.05)
        app = _app(providers=providers)  # type: ignore[arg-type]
        with TestClient(app) as client, _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            assert json.loads(websocket.receive_text())["type"] == "approval_request"
            # Deliberately don't answer -- let it time out.

            start = json.loads(websocket.receive_text())
            messages = [start, *_drain_until(websocket, "done")]

        assert start["type"] == "start"
        assert start["data"]["notice"] is not None
        assert "timed out" in start["data"]["notice"].lower()
        assert messages[-1]["data"]["provider"] == "gemini"

    def test_disconnect_while_awaiting_approval_is_clean(self, client: TestClient) -> None:
        """No exception should escape the server; the connection just
        ends. If the server were leaking a task or hanging, this test
        would hang or error instead of completing.
        """
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            assert json.loads(websocket.receive_text())["type"] == "approval_request"
            # Exit the `with` here instead of answering.


class TestPerProviderBudgets:
    def test_claude_budget_trips_independently_of_gemini(self, client: TestClient) -> None:
        for _ in range(_CLAUDE_LIMITS.max_requests_per_minute):
            with _connect(client) as websocket:
                websocket.send_text(
                    json.dumps({"type": "chat", "data": {"message": "fix this bug"}})
                )
                approval = json.loads(websocket.receive_text())
                assert approval["type"] == "approval_request"
                _answer_approval(websocket, approval, True)
                _drain_until(websocket, "done")

        # Claude's (tighter) limit is now exhausted; Gemini must be unaffected.
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "salom"}}))
            messages = _drain_until(websocket, "done")
        assert messages[-1]["data"]["provider"] == "gemini"

        # One more approved Claude request should now be rejected by ITS budget.
        with _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            approval = json.loads(websocket.receive_text())
            assert approval["type"] == "approval_request"
            _answer_approval(websocket, approval, True)
            # "start" is sent before stream_reply() is entered (and so
            # before its internal budget check runs) -- see
            # chat_service.stream_reply(); the error follows immediately.
            assert json.loads(websocket.receive_text())["type"] == "start"
            error = json.loads(websocket.receive_text())

        assert error["type"] == "error"
        assert error["data"]["code"] == "BUDGET_EXCEEDED"

    def test_claude_budget_trip_does_not_silently_fall_back_to_gemini(
        self, providers: dict[str, FakeProvider], gemini_provider: FakeProvider
    ) -> None:
        providers["claude"].raise_error = LLMRateLimitError("claude is out of budget")
        app = _app(providers=providers)  # type: ignore[arg-type]
        with TestClient(app) as client, _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "fix this bug"}}))
            approval = json.loads(websocket.receive_text())
            assert approval["type"] == "approval_request"
            _answer_approval(websocket, approval, True)
            assert json.loads(websocket.receive_text())["type"] == "start"
            error = json.loads(websocket.receive_text())

        assert error["type"] == "error"
        assert error["data"]["code"] == "PROVIDER_RATE_LIMIT"
        # Gemini was never silently substituted in.
        assert len(gemini_provider.received_messages) == 0


class TestWebSocketStreamingRegressionFrom2A:
    def test_happy_path_still_streams_tokens_progressively(
        self, gemini_provider: FakeProvider
    ) -> None:
        gemini_provider.chunks = ["Sal", "om", "!"]
        app = _app(providers={"gemini": gemini_provider, "claude": FakeProvider()})  # type: ignore[arg-type]
        with TestClient(app) as client, _connect(client) as websocket:
            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "hi"}}))
            messages = _drain_until(websocket, "done")

        tokens = [m["data"]["text"] for m in messages if m["type"] == "token"]
        assert tokens == ["Sal", "om", "!"]

    def test_invalid_message_shape_returns_error_without_closing_connection(
        self, client: TestClient
    ) -> None:
        with _connect(client) as websocket:
            websocket.send_text("not valid json")
            error = json.loads(websocket.receive_text())
            assert error["type"] == "error"
            assert error["data"]["code"] == "INVALID_MESSAGE"

            websocket.send_text(json.dumps({"type": "chat", "data": {"message": "hi"}}))
            start = json.loads(websocket.receive_text())
            assert start["type"] == "start"

    def test_stray_approval_response_is_rejected(self, client: TestClient) -> None:
        with _connect(client) as websocket:
            websocket.send_text(
                json.dumps({"type": "approval_response", "data": {"approved": True}})
            )
            error = json.loads(websocket.receive_text())

        assert error["type"] == "error"
        assert "No approval is currently pending" in error["data"]["message"]


def test_correlation_id_header_still_round_trips(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Correlation-ID": "client-generated-id"})

    assert response.headers["x-correlation-id"] == "client-generated-id"


def test_generated_correlation_id_is_a_uuid4(client: TestClient) -> None:
    response = client.get("/health")
    uuid.UUID(response.headers["x-correlation-id"], version=4)
