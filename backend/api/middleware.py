"""Correlation ID middleware.

Every request gets a correlation ID (docs/OBSERVABILITY.md §6
"Distributed Tracing", docs/LOGGING.md §9 "Correlation IDs"): read from
the incoming ``X-Correlation-ID`` header if present, otherwise
generated as a UUID4. It is stored in the ContextVar owned by
``backend.core.logging`` (see that module's docstring for why the
ContextVar lives in ``core`` rather than here) so any code running
within the request — route handlers, logging calls deep in a call
stack — can read it without threading it through every function
signature, then attached to the response header so the client can
correlate its own logs with the server's.

Implemented as a raw ASGI middleware rather than Starlette's
``BaseHTTPMiddleware`` so it applies uniformly to both HTTP requests and
the ``/ws`` WebSocket handshake — ``BaseHTTPMiddleware`` only wraps the
``"http"`` ASGI scope, not ``"websocket"``.

Browser ``WebSocket`` clients cannot set custom headers on the
handshake request (no ``X-Correlation-ID`` header is possible there),
so for ``"websocket"`` scopes this middleware falls back to a
``correlation_id`` query parameter — see ``frontend/src/api/ws.ts``,
which appends it to the connection URL for exactly this reason.
"""

from __future__ import annotations

import uuid
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.core.logging import reset_correlation_id, set_correlation_id

CORRELATION_ID_HEADER = b"x-correlation-id"


class CorrelationIdMiddleware:
    """ASGI middleware that assigns/propagates the request's correlation ID.

    Each request is handled in its own asyncio Task by the ASGI server,
    and ``ContextVar`` state is isolated per task, so setting it here is
    safe under concurrent requests without any explicit locking.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        incoming = headers.get(CORRELATION_ID_HEADER)
        if incoming:
            correlation_id = incoming.decode("latin-1")
        elif scope["type"] == "websocket":
            correlation_id = _correlation_id_from_query(scope) or str(uuid.uuid4())
        else:
            correlation_id = str(uuid.uuid4())

        token = set_correlation_id(correlation_id)
        try:
            if scope["type"] == "http":
                await self._app(scope, receive, _attach_header(send, correlation_id))
            else:
                await self._app(scope, receive, send)
        finally:
            reset_correlation_id(token)


def _correlation_id_from_query(scope: Scope) -> str | None:
    query_string = scope.get("query_string", b"").decode("latin-1")
    values = parse_qs(query_string).get("correlation_id")
    return values[0] if values else None


def _attach_header(send: Send, correlation_id: str) -> Send:
    """Wrap ``send`` so the correlation ID is added to the response headers."""

    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = list(message.get("headers", []))
            headers.append((CORRELATION_ID_HEADER, correlation_id.encode("latin-1")))
            message["headers"] = headers
        await send(message)

    return wrapped
