"""Unit tests for backend.api.middleware.CorrelationIdMiddleware.

Uses a bare Starlette app (not the full backend.bootstrap.create_app())
so this exercises the middleware in isolation from routing/business
concerns — see tests/integration/test_api.py for the end-to-end
round trip through the real app.
"""

from __future__ import annotations

import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from backend.api.middleware import CorrelationIdMiddleware
from backend.core.logging import get_correlation_id


async def _echo_correlation_id(_request: Request) -> PlainTextResponse:
    return PlainTextResponse(get_correlation_id())


async def _ws_echo_correlation_id(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_text(get_correlation_id())
    await websocket.close()


def _build_app() -> Starlette:
    app = Starlette(
        routes=[
            Route("/echo", _echo_correlation_id),
            WebSocketRoute("/ws-echo", _ws_echo_correlation_id),
        ]
    )
    app.add_middleware(CorrelationIdMiddleware)
    return app


class TestCorrelationIdMiddleware:
    def test_generates_uuid4_when_header_absent(self) -> None:
        client = TestClient(_build_app())
        response = client.get("/echo")

        body = response.text
        parsed = uuid.UUID(body, version=4)  # raises if not a valid UUID4
        assert str(parsed) == body
        assert response.headers["x-correlation-id"] == body

    def test_propagates_incoming_header(self) -> None:
        client = TestClient(_build_app())
        response = client.get("/echo", headers={"X-Correlation-ID": "caller-supplied-id"})

        assert response.text == "caller-supplied-id"
        assert response.headers["x-correlation-id"] == "caller-supplied-id"

    def test_get_correlation_id_is_empty_outside_a_request(self) -> None:
        assert get_correlation_id() == ""

    def test_each_request_gets_an_isolated_value(self) -> None:
        client = TestClient(_build_app())
        first = client.get("/echo", headers={"X-Correlation-ID": "first"})
        second = client.get("/echo", headers={"X-Correlation-ID": "second"})

        assert first.text == "first"
        assert second.text == "second"

    def test_websocket_reads_correlation_id_from_query_param(self) -> None:
        """Browsers cannot set custom headers on a WebSocket handshake,
        so the client passes the correlation ID as a query parameter
        instead (see frontend/src/api/ws.ts) — the middleware must fall
        back to reading it from there for "websocket" scopes.
        """
        client = TestClient(_build_app())
        with client.websocket_connect("/ws-echo?correlation_id=ws-corr-1") as websocket:
            assert websocket.receive_text() == "ws-corr-1"

    def test_websocket_generates_uuid4_when_query_param_absent(self) -> None:
        client = TestClient(_build_app())
        with client.websocket_connect("/ws-echo") as websocket:
            body = websocket.receive_text()
            uuid.UUID(body, version=4)  # raises if not a valid UUID4
