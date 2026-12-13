"""API request/response schemas.

The response envelope follows docs/API_SPECIFICATION.md §6 exactly:
success responses are ``{"success": true, "data": ..., "metadata": ...,
"message": ...}``; failures are ``{"success": false, "error": {"code",
"message"}}``. Every route in ``backend/api/routes.py`` returns one of
these two shapes — never a bare payload — per §25 ("every endpoint must
return standardized responses").
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ApiError(BaseModel):
    """Error payload for a failure response.

    Shape matches ERROR_HANDLING.md §18's exact example
    (``{"code", "message", "details"}``) — ``details`` is optional
    structured context for the client; internal stack traces must never
    go in it (§18: "Internal stack traces must never be exposed").
    """

    code: str
    message: str
    details: dict[str, Any] | None = None


class ApiResponse(BaseModel, Generic[T]):
    """Standard success envelope (API_SPECIFICATION.md §6)."""

    success: bool = True
    data: T
    metadata: dict[str, Any] = Field(default_factory=dict)
    message: str | None = None


class ApiErrorResponse(BaseModel):
    """Standard failure envelope (API_SPECIFICATION.md §6)."""

    success: bool = False
    error: ApiError


class ChatRequest(BaseModel):
    """Request body for ``POST /api/v1/chat``."""

    message: str = Field(min_length=1, description="The user's chat message.")


class ChatResponse(BaseModel):
    """Response payload (wrapped in ``ApiResponse``) for ``POST /api/v1/chat``.

    A real, complete Gemini response (Phase 2A) — non-streaming, and
    stateless (no conversation history; see backend/api/chat_service.py).
    The streaming, history-aware path is the ``/ws`` endpoint; this is
    the REST fallback, sharing the same provider/budget/error-handling
    code through ``chat_service.generate_reply()``.
    """

    message: str
    correlation_id: str


class WorkflowSummary(BaseModel):
    """One workflow's owner-facing status (Phase 5). No definition body —
    this is the "what's scheduled and is it healthy" view; the full
    definition is available via the manager for the (deferred) HUD editor.
    """

    id: str
    name: str
    status: str
    enabled: bool
    next_run_at: float | None
    last_run_at: str | None


class WorkflowListResponse(BaseModel):
    """Response payload for ``GET /api/v1/workflows``."""

    workflows: list[WorkflowSummary]


class NotificationItem(BaseModel):
    """One unacknowledged workflow notification (Phase 5) — the VISIBLE
    surface for "what needs my attention / what happened while I slept".
    """

    id: str
    workflow_id: str
    run_id: str | None
    kind: str
    message: str
    created_at: str


class NotificationsResponse(BaseModel):
    """Response payload for ``GET /api/v1/workflows/notifications``."""

    count: int
    notifications: list[NotificationItem]


class TranscribeResponse(BaseModel):
    """Response payload (wrapped in ``ApiResponse``) for
    ``POST /api/v1/voice/transcribe``. ``transcript`` is ``""`` for
    silence — a normal outcome, not an error (see ``IVoice.transcribe``).
    ``language`` (ISO 639-1, e.g. ``"en"``/``"ru"``/``"uz"``) is the
    FORCED language if the request supplied one, else Whisper's own
    auto-detected guess (unreliable for Uzbek — Phase 6.1's finding); it
    is ``None`` alongside an empty transcript. The client threads this
    back into the spoken reply (the ``speak_request`` WS message) so the
    voice matches the language that was actually spoken.
    """

    transcript: str
    language: str | None = None


class HealthResponse(BaseModel):
    """Response payload (wrapped in ``ApiResponse``) for ``GET /health``.

    docs/API_SPECIFICATION.md §7 documents this endpoint's target shape
    as reporting API, Database, Redis, Qdrant, and AI Provider status.
    None of those other services exist yet in this phase — they are
    deferred per the vertical-slice roadmap — so only ``services["api"]``
    is reported here. Fabricating statuses for services that don't exist
    would violate CODING_STANDARDS.md's "explicit over implicit" rule;
    the remaining entries are added as each service is actually built.

    ``managers`` (Phase 7): each subsystem Manager's OWN already-existing
    ``health()`` — Database/Voice/Workflow/Memory/Knowledge — surfaced
    through this same endpoint rather than a new one. A manager absent
    from the hermetic-test wiring (no database injected) is simply
    omitted, never faked as healthy. This is what the HUD's system-vitals
    region reads; an unhealthy/absent manager must show that honestly.
    """

    status: str
    services: dict[str, str]
    managers: dict[str, str] = Field(default_factory=dict)


class RecentFactItem(BaseModel):
    """One recently-remembered fact (Phase 7) — the exact same shape
    ``recall_facts`` already returns over the governed tool path; this is
    a read-only REST mirror of it for the HUD, not a new capability.
    """

    subject: str
    value: str
    confidence: float
    source: str
    created_by: str
    created_at: str


class RecentFactsResponse(BaseModel):
    """Response payload for ``GET /api/v1/memory/recent``."""

    facts: list[RecentFactItem]


class KnowledgeSummaryResponse(BaseModel):
    """Response payload for ``GET /api/v1/knowledge/summary`` — a
    read-only mirror of ``KnowledgeManager.status()``/``health()``, both
    of which already exist; no new manager capability.
    """

    total_documents: int
    total_chunks: int
    pending_embeddings: int
    status: str


class AuditEntryItem(BaseModel):
    """One audit-log entry (Phase 7), already secret-redacted at write
    time (``backend/security/audit.py``) — the hash-chain-internal fields
    (``entry_hash``/``prev_hash``) are stripped here; they verify
    integrity, they aren't owner-facing activity.
    """

    timestamp: str
    tool: str
    operation: str
    decision: str
    outcome: str
    target: str
    reason: str
    component: str


class AuditRecentResponse(BaseModel):
    """Response payload for ``GET /api/v1/audit/recent``."""

    entries: list[AuditEntryItem]


# ---------------------------------------------------------------------------
# Cowork Zone (COWORK_ZONE.md §15) — read-only in Phase 0
# ---------------------------------------------------------------------------
#
# §15's panel also specifies an approval inbox, a kill switch, an autonomy
# console and drag-to-reschedule. All of those are command surfaces, and
# Phase 0's UI is deliberately read-only — so the schemas below describe
# only what can be observed. Adding a response model for a command that
# does not exist would advertise capability the backend cannot honour.


class ZoneSummary(BaseModel):
    """One zone in the zone list."""

    id: str
    name: str
    status: str
    kill_switch: bool
    paused_reason: str | None = None


class ZoneListResponse(BaseModel):
    """``GET /api/v1/cowork/zones``."""

    zones: list[ZoneSummary]


class MemberSummary(BaseModel):
    """A zone member — one lane in the UI panel."""

    agent_name: str
    capabilities: list[str]
    permission_scopes: list[str]
    enabled: bool


class SurfaceLockSummary(BaseModel):
    """A currently-held surface lock."""

    surface_key: str
    holder_agent: str
    acquired_at: datetime
    expires_at: datetime


class ZoneStatusResponse(BaseModel):
    """``GET /api/v1/cowork/zones/{id}/status``.

    ``board`` is a status -> count map: the §13 "board depth by status"
    metric, sent as counts rather than as tasks so the panel's header can
    render without fetching the board itself.
    """

    zone: ZoneSummary
    board: dict[str, int]
    members: list[MemberSummary]
    held_locks: list[SurfaceLockSummary]
    accepting_work: bool


class TaskSummary(BaseModel):
    """One task on the board.

    ``payload`` is deliberately absent. It is arbitrary caller-supplied
    data — a DM body once channels exist — and §9/§14 keep that off
    observation surfaces. Identifiers are enough to render a board and
    to trace a task by ``correlation_id``.
    """

    id: str
    task_type: str
    status: str
    priority: int
    attempt_count: int
    max_attempts: int
    correlation_id: str
    dedupe_key: str | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    available_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ZoneTasksResponse(BaseModel):
    """``GET /api/v1/cowork/zones/{id}/tasks``."""

    zone_id: str
    count: int
    tasks: list[TaskSummary]


class ChannelSummary(BaseModel):
    """One adapter's declared capabilities and current health."""

    channel: str
    capabilities: list[str]
    status: str
    checks: dict[str, Any]


class ChannelListResponse(BaseModel):
    """``GET /api/v1/cowork/channels``."""

    count: int
    channels: list[ChannelSummary]


class CoworkEventMessage(BaseModel):
    """One event pushed over the cowork WebSocket.

    Mirrors the ``Event`` envelope (EVENT_SYSTEM.md §8) minus
    ``metadata``, which carries nothing a timeline renders. The payload
    is forwarded as published — the publisher already excluded content
    per §9/§23, so no second filter is applied here that could drift out
    of step with the first.
    """

    type: Literal["cowork_event"] = "cowork_event"
    event_id: str
    event_type: str
    timestamp: datetime
    source: str
    correlation_id: str
    trace_id: str
    version: str
    payload: dict[str, Any]
