"""Minimal structured logging + the correlation ID context.

**Not** the Logging Manager described in docs/LOGGING.md — that full
component (log categories, rotation, retention, audit trail, per-
subsystem loggers) is a later phase per the project's vertical-slice
roadmap. This module is just enough to satisfy docs/LOGGING.md §8
(required fields: timestamp, level, component, event, correlation ID,
message) and docs/OBSERVABILITY.md §6 (every request traceable via its
correlation ID) for Phase 1: one ContextVar, one JSON formatter, one
setup function. Deliberately small so it is trivial to delete and
replace wholesale once the real Logging Manager is built.

**Why the correlation ID ContextVar lives here and not in
``backend/api/middleware.py``:** docs/ARCHITECTURE.md §4 ("each layer
only communicates with the layer below it") places ``api`` above
``core``. ``core`` must never import from ``api``, so state that both
layers need has to live in the lower layer. ``backend/api/middleware.py``
*sets* this ContextVar once per request; this module only *reads* it
when formatting a log line.

**Secret redaction (Phase 2A, docs/SECURITY.md §6 "mask secrets in
logs" / docs/MODEL_PROVIDER.md §17 "API keys must never appear in
logs"):** ``register_secret()`` records a value that must never reach
log output; the formatter redacts every registered value from every
line it emits, regardless of which field it appears in. This is a
deliberate, narrow exception to this project's "no global mutable
state" default (see ``backend/core/container.py``'s module docstring):
unlike the correlation ID (legitimately per-request, hence a
``ContextVar``), "this value must never be logged" is inherently
process-wide information — a secret loaded once during startup must
stay redacted for every subsequent log line from any request, not just
the one that loaded it. ``backend.security.secrets`` is the only
caller; nothing else should need this.
"""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

_correlation_id: ContextVar[str] = ContextVar("correlation_id", default="")
# The DURABLE session id for the connection currently being handled (Phase 3).
# Distinct from the correlation id: the correlation id is a per-request trace,
# the session id is the durable conversation a fact's provenance references.
# Set once per WS message by the route after resolving the session; read by
# the memory tool to stamp a fact's source. Empty outside a session context.
_session_id: ContextVar[str] = ContextVar("session_id", default="")
_REDACTED = "***REDACTED***"
_known_secrets: set[str] = set()


def register_secret(value: str) -> None:
    """Register a value that must be redacted from all future log output.

    Called once when a secret is loaded — see
    ``backend.security.secrets.get_api_key()``. Blank/whitespace-only
    values are ignored: redacting an empty string would match (and
    corrupt) every log line without protecting anything real.
    """
    if value.strip():
        _known_secrets.add(value)


def redact_secrets(text: str) -> str:
    """Replace every registered secret in ``text`` with a placeholder.

    Extracted from ``_JsonFormatter`` (below) so the security audit log
    (``backend/security/audit.py``) applies the exact same redaction to
    its own separate output stream — a secret must never reach EITHER
    the debug log or the audit log (SECURITY.md §6, TOOLS.md §28).
    """
    for secret in _known_secrets:
        text = text.replace(secret, _REDACTED)
    return text


def get_correlation_id() -> str:
    """Return the correlation ID for the request currently being handled.

    Returns ``""`` outside of a request context (e.g. at import time,
    or in a unit test that doesn't go through
    ``CorrelationIdMiddleware``) — code that always runs inside a
    request should never observe that value.
    """
    return _correlation_id.get()


def set_correlation_id(correlation_id: str) -> Token[str]:
    """Set the correlation ID for the current context.

    Returns a token for use with ``reset_correlation_id()``. Called by
    ``backend.api.middleware.CorrelationIdMiddleware``, once per request.
    """
    return _correlation_id.set(correlation_id)


def reset_correlation_id(token: Token[str]) -> None:
    """Undo a prior ``set_correlation_id()`` call."""
    _correlation_id.reset(token)


def get_current_session_id() -> str:
    """Return the durable session id for the connection currently being
    handled, or ``""`` outside a session context (Phase 3).
    """
    return _session_id.get()


def set_current_session_id(session_id: str) -> Token[str]:
    """Set the durable session id for the current context. Called by the WS
    route once per message, after resolving the session.
    """
    return _session_id.set(session_id)


def reset_current_session_id(token: Token[str]) -> None:
    """Undo a prior ``set_current_session_id()`` call."""
    _session_id.reset(token)


_STANDARD_LOG_RECORD_ATTRS = frozenset(
    logging.LogRecord(
        name="", level=0, pathname="", lineno=0, msg="", args=(), exc_info=None
    ).__dict__
)


class _JsonFormatter(logging.Formatter):
    """Formats each log record as a single JSON line (LOGGING.md §6).

    Any caller-supplied ``extra={...}`` field (e.g. ``logger.info(...,
    extra={"input_tokens": 12})`` — see ``backend/services/budget.py``)
    is included in the output automatically: this walks the record for
    attributes beyond logging's own standard set, rather than requiring
    every call site's custom field to be hardcoded here.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "component": record.name,
            "event": getattr(record, "event", record.getMessage()),
            "correlation_id": get_correlation_id(),
            "message": record.getMessage(),
        }
        extra_keys = set(record.__dict__) - _STANDARD_LOG_RECORD_ATTRS - {"event"}
        for key in sorted(extra_keys):
            payload[key] = record.__dict__[key]
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        serialized = redact_secrets(json.dumps(payload, default=str))
        return serialized


def configure_logging(level: str = "INFO") -> None:
    """Configure the root logger to emit structured JSON lines to stdout.

    Idempotent: safe to call more than once (e.g. once from
    ``backend.main`` and again from a test) — clears any previously
    installed handlers on the root logger before adding its own,
    rather than stacking duplicate handlers on repeat calls.
    """
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(_JsonFormatter())
    root.addHandler(stream_handler)
