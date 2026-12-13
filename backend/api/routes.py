"""API routes.

Chat (2A/2A2): streaming chat over ``/ws`` with a pre-flight
provider-switch approval; ``POST /api/v1/chat`` as the non-streaming
fallback; ``GET /health`` reporting every provider's health.

Tools (2B): a deliberately thin ``/tool`` command path from the chat
box to the Tool Manager — see ``_handle_tool_command``, which is
**explicitly a Phase-2B demonstration stand-in for the future Agent
layer**, not the real dispatch path. The LLM cannot call tools; a human
types a structured command. Both the provider-switch approval and the
tool approval go through the ONE shared primitive in
``backend/api/approval.py`` (Task 0) — the chat route calls it directly;
the Tool Manager reaches it via an injected callback built by
``_make_tool_approval_callback`` (which interprets a timeout as DENIAL,
fail secure, unlike the provider-switch path).

Routers are built by factory functions taking already-resolved
singletons — only ``backend/bootstrap.py`` may hold the ServiceRegistry.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from contextlib import aclosing
from pathlib import Path
from typing import cast

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, ValidationError

from backend.agents import AgentOrchestrator
from backend.agents.base import AgentOutcomeKind, ToolInvocation
from backend.api.approval import request_approval
from backend.api.chat_service import generate_reply, stream_reply
from backend.api.error_handlers import status_and_code_for
from backend.api.schemas import (
    ApiResponse,
    AuditEntryItem,
    AuditRecentResponse,
    ChannelListResponse,
    ChannelSummary,
    ChatRequest,
    ChatResponse,
    CoworkEventMessage,
    HealthResponse,
    KnowledgeSummaryResponse,
    MemberSummary,
    NotificationItem,
    NotificationsResponse,
    RecentFactItem,
    RecentFactsResponse,
    SurfaceLockSummary,
    TaskSummary,
    TranscribeResponse,
    WorkflowListResponse,
    WorkflowSummary,
    ZoneListResponse,
    ZoneStatusResponse,
    ZoneSummary,
    ZoneTasksResponse,
)
from backend.api.ws_protocol import (
    ApprovalRequestData,
    ApprovalRequestMessage,
    ApprovalResponseMessage,
    AudioLevelData,
    AudioLevelMessage,
    ChatWSRequest,
    DoneMessage,
    DoneMessageData,
    ErrorMessage,
    ErrorMessageData,
    LiveStateMessage,
    LiveTranscriptMessage,
    SessionMessage,
    SessionMessageData,
    SpeakRequestData,
    SpeakRequestMessage,
    SpeechDoneMessage,
    StartMessage,
    StartMessageData,
    TokenMessage,
    TokenMessageData,
    ToolResultData,
    ToolResultMessage,
    UsageData,
    parse_client_message,
)
from backend.core.interfaces import (
    Event,
    HealthReport,
    IConversationMemory,
    IEventBus,
    ILLMProvider,
    IManager,
    IMemory,
    ISessionStore,
    IVoice,
    IWorkflow,
    LLMFinishReason,
    SynthesisError,
    TaskStatus,
    ToolApprovalCallback,
    ToolApprovalRequest,
    TranscriptionError,
    ZoneState,
)
from backend.core.llm_exceptions import LLMProviderError
from backend.core.logging import (
    get_correlation_id,
    reset_current_session_id,
    set_current_session_id,
)
from backend.core.result import ErrorResult, Ok
from backend.events.types import ZONE_STREAM_PATTERNS
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.cowork.cowork_manager import CoworkManager
from backend.managers.tool_manager import ToolManager
from backend.security.audit import read_recent_entries
from backend.services.budget import BudgetExceededError, BudgetGuard
from backend.services.router import DEFAULT_PROVIDER, SUGGESTED_PROVIDER, classify
from backend.services.voice_broadcast import VoiceBroadcast

logger = logging.getLogger(__name__)

_APPROVAL_TIMEOUT_SECONDS = 30.0
_TOOL_COMMAND_PREFIX = "/tool "

_ServerMessage = (
    SessionMessage
    | StartMessage
    | TokenMessage
    | DoneMessage
    | ErrorMessage
    | ToolResultMessage
    | AudioLevelMessage
    | SpeechDoneMessage
    | LiveTranscriptMessage
    | LiveStateMessage
)


def build_health_router(
    providers: dict[str, ILLMProvider], managers: dict[str, IManager] | None = None
) -> APIRouter:
    """``managers`` (Phase 7): name -> Manager, each already implementing
    ``IManager.health()`` from its own phase (Database/Voice/Workflow/
    Memory/Knowledge) — this enriches the EXISTING endpoint with data that
    already existed but was never surfaced, rather than adding a new one.
    A manager absent from a given wiring (e.g. the hermetic in-memory
    conversation store, which has no database) is simply omitted from
    ``managers`` by the caller — never faked as healthy.
    """
    router = APIRouter(tags=["health"])
    manager_map = managers or {}

    @router.get("/health", response_model=ApiResponse[HealthResponse])
    async def get_health() -> ApiResponse[HealthResponse]:
        provider_results = await asyncio.gather(*(p.health_check() for p in providers.values()))
        services = {"api": "healthy"}
        for name, result in zip(providers, provider_results, strict=True):
            services[name] = str(result.get("status", "unknown"))

        manager_names = list(manager_map)
        manager_results = await asyncio.gather(*(m.health() for m in manager_map.values()))
        managers_status = {
            name: str(result.get("status", "unknown"))
            for name, result in zip(manager_names, manager_results, strict=True)
        }

        all_statuses = (*services.values(), *managers_status.values())
        overall = "healthy" if all(status == "healthy" for status in all_statuses) else "degraded"
        payload = HealthResponse(status=overall, services=services, managers=managers_status)
        return ApiResponse(data=payload)

    return router


def build_memory_router(memory: IMemory) -> APIRouter:
    """Read-only REST mirror of the ``recall_facts`` tool's own output
    (Phase 7) — the HUD's memory-activity region. No new manager
    capability: ``IMemory.recall()`` with no filters already returns the
    most recent facts (Phase 3's "recent when no filter" behavior).
    """
    router = APIRouter(prefix="/api/v1/memory", tags=["memory"])

    @router.get("/recent", response_model=ApiResponse[RecentFactsResponse])
    async def recent_facts() -> ApiResponse[RecentFactsResponse]:
        facts = await memory.recall(limit=10)
        items = [
            RecentFactItem(
                subject=f.subject,
                value=f.value,
                confidence=f.confidence,
                source=f"{f.provenance.source_type}:{f.provenance.source_ref}",
                created_by=f.provenance.created_by,
                created_at=f.created_at,
            )
            for f in facts
        ]
        return ApiResponse(data=RecentFactsResponse(facts=items))

    return router


def build_knowledge_summary_router(knowledge: IManager) -> APIRouter:
    """Read-only summary for the HUD's knowledge-activity region (Phase
    7). Typed against ``IManager`` deliberately — ``status()``/``health()``
    are the only two methods this calls, and both already exist; there is
    no "recent chunks" query to mirror (unlike facts, chunks have no
    existing "most recent" mode), so this is a summary, not an activity
    list — see the Task 0 report for why that scope was chosen.
    """
    router = APIRouter(prefix="/api/v1/knowledge", tags=["knowledge"])

    @router.get("/summary", response_model=ApiResponse[KnowledgeSummaryResponse])
    async def summary() -> ApiResponse[KnowledgeSummaryResponse]:
        status = await knowledge.status()
        health = await knowledge.health()
        payload = KnowledgeSummaryResponse(
            total_documents=int(status.get("total_documents", 0)),
            total_chunks=int(health.get("chunks", 0)),
            pending_embeddings=int(health.get("pending_embeddings", 0)),
            status=str(health.get("status", "unknown")),
        )
        return ApiResponse(data=payload)

    return router


def build_audit_router(audit_path: Path) -> APIRouter:
    """Read-only recent-activity view (Phase 7) — the HUD's audit-trail
    region. ``read_recent_entries`` is a pure read with no side effects;
    entries were already secret-redacted before they were ever written
    (``AuditLog.record``), so nothing new needs redacting here.
    """
    router = APIRouter(prefix="/api/v1/audit", tags=["audit"])

    @router.get("/recent", response_model=ApiResponse[AuditRecentResponse])
    async def recent(limit: int = 20) -> ApiResponse[AuditRecentResponse]:
        bounded_limit = max(1, min(limit, 100))
        raw_entries = read_recent_entries(audit_path, limit=bounded_limit)
        items = [
            AuditEntryItem(
                timestamp=str(e.get("timestamp", "")),
                tool=str(e.get("tool", "")),
                operation=str(e.get("operation", "")),
                decision=str(e.get("decision", "")),
                outcome=str(e.get("outcome", "")),
                target=str(e.get("target", "")),
                reason=str(e.get("reason", "")),
                component=str(e.get("component", "")),
            )
            for e in raw_entries
        ]
        return ApiResponse(data=AuditRecentResponse(entries=items))

    return router


def build_voice_router(voice: IVoice) -> APIRouter:
    """Voice is a TRANSPORT, not a new pipeline (Phase 6): this stateless
    endpoint does audio->text conversion ONLY. It does not touch chat,
    sessions, tools, or approval — the frontend takes the transcript from
    ``/transcribe`` and feeds it into the EXISTING
    ``ChatSocket.sendChat`` / ``sendApprovalResponse`` a typed message
    already uses. Nothing here grants any new authority.

    **Text->speech is deliberately NOT here.** A ``POST /synthesize``
    endpoint returning ``audio/mpeg`` used to sit alongside this one, for
    a client that fetched the bytes and played them through an ``<audio>``
    element. Phase 7.1 moved playback into the backend process itself
    (``VoiceManager.speak_and_play`` over the ``speak_request`` WS
    message), which left that endpoint with no caller at all — it was
    removed rather than kept as a second, untravelled way to reach the
    same synthesis. TTS now has exactly one route in: the WS path in
    ``build_ws_router``.
    """
    router = APIRouter(prefix="/api/v1/voice", tags=["voice"])

    @router.post("/transcribe", response_model=ApiResponse[TranscribeResponse])
    async def transcribe(
        audio: UploadFile = File(...),  # noqa: B008 - FastAPI's documented DI pattern
        language: str | None = Form(None),  # noqa: B008 - FastAPI's documented DI pattern
    ) -> ApiResponse[TranscribeResponse]:
        """``language`` (ISO 639-1, optional multipart form field) FORCES
        decoding in that language, skipping auto-detect — the owner's
        per-session preference, set client-side, for Uzbek (see
        ``backend/managers/voice_manager.py``'s module docstring for why
        auto-detect alone isn't enough there). Omitted for English/Russian,
        where auto-detect is already accurate.
        """
        raw = await audio.read()
        try:
            result = await voice.transcribe(raw, language=language)
        except TranscriptionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return ApiResponse(
            data=TranscribeResponse(transcript=result.text, language=result.language)
        )

    return router


def build_workflow_router(workflow_manager: IWorkflow) -> APIRouter:
    """The owner-facing VISIBILITY surface for automation (Phase 5): what is
    scheduled, and what needs attention. This is the "not a log line nobody
    reads" surface — the (deferred) HUD polls these; here it's the honest
    backend the HUD will consume. Read-only plus a notification acknowledge;
    authoring/approving a workflow is done through the Workflow Manager
    directly in v1 (the Planner and a HUD editor are deferred).
    """
    router = APIRouter(prefix="/api/v1/workflows", tags=["workflows"])

    @router.get("", response_model=ApiResponse[WorkflowListResponse])
    async def list_workflows() -> ApiResponse[WorkflowListResponse]:
        workflows = await workflow_manager.list_workflows()
        summaries = [
            WorkflowSummary(
                id=w.id,
                name=w.definition.name,
                status=w.status,
                enabled=w.enabled,
                next_run_at=w.next_run_at,
                last_run_at=w.last_run_at,
            )
            for w in workflows
        ]
        return ApiResponse(data=WorkflowListResponse(workflows=summaries))

    @router.get("/notifications", response_model=ApiResponse[NotificationsResponse])
    async def pending_notifications() -> ApiResponse[NotificationsResponse]:
        pending = await workflow_manager.pending_notifications()
        items = [
            NotificationItem(
                id=n.id,
                workflow_id=n.workflow_id,
                run_id=n.run_id,
                kind=n.kind,
                message=n.message,
                created_at=n.created_at,
            )
            for n in pending
        ]
        payload = NotificationsResponse(count=len(items), notifications=items)
        return ApiResponse(data=payload)

    @router.post(
        "/notifications/{notification_id}/acknowledge",
        response_model=ApiResponse[NotificationsResponse],
    )
    async def acknowledge(notification_id: str) -> ApiResponse[NotificationsResponse]:
        await workflow_manager.acknowledge_notification(notification_id)
        pending = await workflow_manager.pending_notifications()
        items = [
            NotificationItem(
                id=n.id,
                workflow_id=n.workflow_id,
                run_id=n.run_id,
                kind=n.kind,
                message=n.message,
                created_at=n.created_at,
            )
            for n in pending
        ]
        payload = NotificationsResponse(count=len(items), notifications=items)
        return ApiResponse(data=payload)

    return router


def build_chat_router(
    providers: dict[str, ILLMProvider], budgets: dict[str, BudgetGuard], memory: IConversationMemory
) -> APIRouter:
    """``POST /api/v1/chat`` — non-streaming fallback, always the default
    provider, no routing/approval/tools (see 2A2 for why). Errors
    propagate to the registered exception handlers.
    """
    router = APIRouter(prefix="/api/v1", tags=["chat"])

    @router.post("/chat", response_model=ApiResponse[ChatResponse])
    async def post_chat(request: ChatRequest) -> ApiResponse[ChatResponse]:
        correlation_id = get_correlation_id()
        response = await generate_reply(
            provider=providers[DEFAULT_PROVIDER],
            budget=budgets[DEFAULT_PROVIDER],
            memory=memory,
            session_id=None,
            user_message=request.message,
        )
        payload = ChatResponse(message=response.text, correlation_id=correlation_id)
        return ApiResponse(data=payload)

    return router


def build_ws_router(
    providers: dict[str, ILLMProvider],
    budgets: dict[str, BudgetGuard],
    memory: IConversationMemory,
    sessions: ISessionStore,
    tool_manager: ToolManager,
    orchestrator: AgentOrchestrator,
    voice: IVoice,
    voice_broadcast: VoiceBroadcast | None = None,
) -> APIRouter:
    """``/ws`` — natural-language chat driven by the Agent layer (2E), plus
    the lower-level ``/tool`` escape hatch (2B), now backed by durable storage
    (Phase 3).

    Session model (2A2's flagged conflation debt, now paid): the connection is
    NO LONGER the session. On connect the client may send ``?session_id=`` to
    resume a durable session; otherwise a fresh one is minted. The active id is
    sent back (a ``session`` message) for the client to persist and re-send
    next launch — so reopening the app continues the same conversation. The
    correlation id stays a per-request trace; the durable session id is what
    keys conversation memory and stamps a fact's provenance.

    ``voice`` (Phase 7.1): handles ``speak_request`` — the backend now owns
    TTS playback directly (see ``VoiceManager.speak_and_play``), replying on
    this same connection with ``audio_level``/``speech_done`` rather than
    the old REST ``/synthesize`` + client-side ``<audio>`` playback flow.

    This route no longer opens Gemini Live sessions (Phase 8, removed in
    Phase 12): nothing could start one once the HUD's Live button went, and
    the always-on loop now holds a conversation open by itself. It still
    FORWARDS ``live_state``/``live_transcript``, which that loop has
    published since Phase 11 — the names are historical, the messages are
    not.
    """
    router = APIRouter(tags=["websocket"])

    @router.websocket("/ws")
    async def websocket_chat(websocket: WebSocket) -> None:
        await websocket.accept()
        client_session_id = websocket.query_params.get("session_id")
        session_id = await sessions.open_session(client_session_id)
        # Bind this durable session to the context so memory writes (e.g. a
        # remembered fact's provenance) reference the right conversation.
        token = set_current_session_id(session_id)

        # Watch the always-on voice loop (Phase 11). It is process-wide and
        # has no connection of its own, so this is the only way the HUD
        # learns that Jarvis heard its name. Subscribing per connection
        # keeps that fan-out out of the loop itself.
        async def _forward_voice_event(message: BaseModel) -> None:
            await _send(websocket, cast("_ServerMessage", message))

        if voice_broadcast is not None:
            voice_broadcast.subscribe(_forward_voice_event)
        try:
            await _send(websocket, SessionMessage(data=SessionMessageData(session_id=session_id)))
            while True:
                raw_message = await websocket.receive_text()
                await _dispatch_top_level_message(
                    websocket,
                    raw_message,
                    providers=providers,
                    budgets=budgets,
                    memory=memory,
                    tool_manager=tool_manager,
                    orchestrator=orchestrator,
                    voice=voice,
                    session_id=session_id,
                )
        except WebSocketDisconnect:
            logger.info("websocket disconnected", extra={"event": "WsDisconnected"})
        except RuntimeError:
            # A client that connects then disconnects almost immediately
            # (live-observed: React StrictMode's dev-mode double-invoked
            # connect effect closes the FIRST of two rapid connections
            # mid-handshake) can race this coroutine writing to an
            # already-closed transport — asyncio raises RuntimeError for
            # that, not WebSocketDisconnect, because Starlette's own
            # connection-state tracking hasn't caught up with the
            # underlying transport tearing down. A genuine network drop
            # mid-send hits this exact same path. Either way the client is
            # already gone and there is nothing left to send it — logged,
            # not left to propagate as an unhandled exception (this was
            # reaching the ASGI server's own error logging, unhandled,
            # before this fix).
            logger.exception(
                "websocket send failed on an already-closed transport",
                extra={"event": "WsTransportClosed"},
            )
        finally:
            if voice_broadcast is not None:
                voice_broadcast.unsubscribe(_forward_voice_event)
            reset_current_session_id(token)

    return router


async def _dispatch_top_level_message(
    websocket: WebSocket,
    raw_message: str,
    *,
    providers: dict[str, ILLMProvider],
    budgets: dict[str, BudgetGuard],
    memory: IConversationMemory,
    tool_manager: ToolManager,
    orchestrator: AgentOrchestrator,
    voice: IVoice,
    session_id: str,
) -> None:
    try:
        message = parse_client_message(raw_message)
    except ValidationError:
        await _send(websocket, _invalid_message('expected {"type": "chat", "data": {...}}.'))
        return

    if isinstance(message, ApprovalResponseMessage):
        # A real pending approval is answered inside request_approval's own
        # receive_text() call, never here — one arriving at the top level
        # means no approval is in flight.
        await _send(websocket, _invalid_message("No approval is currently pending."))
        return

    if isinstance(message, SpeakRequestMessage):
        await _handle_speak_request(websocket, message.data, voice=voice)
        return

    if message.data.message.startswith(_TOOL_COMMAND_PREFIX):
        await _handle_tool_command(websocket, message.data.message, tool_manager=tool_manager)
        return

    await _handle_chat_message(
        websocket,
        message,
        providers=providers,
        budgets=budgets,
        memory=memory,
        orchestrator=orchestrator,
        session_id=session_id,
    )


# ---------------------------------------------------------------------------
# Tool demo path (Phase 2B) — TEMPORARY stand-in for the future Agent layer
# ---------------------------------------------------------------------------


class _ToolCommand(BaseModel):
    """Shape of the JSON after ``/tool``. Validated here so a malformed
    command is rejected before it reaches the Tool Manager. This whole
    command path is a Phase-2B demonstration harness — the real path is a
    future Agent deciding to call a tool, not a human typing JSON.
    """

    tool: str
    operation: str
    arguments: dict[str, object] = {}


async def _handle_tool_command(
    websocket: WebSocket, message: str, *, tool_manager: ToolManager
) -> None:
    raw = message[len(_TOOL_COMMAND_PREFIX) :].strip()
    try:
        command = _ToolCommand.model_validate_json(raw)
    except ValidationError:
        await _send(
            websocket,
            _invalid_message(
                'expected /tool {"tool": "...", "operation": "...", "arguments": {...}}'
            ),
        )
        return

    envelope = await tool_manager.invoke(
        command.tool,
        command.operation,
        command.arguments,
        approval_callback=_make_tool_approval_callback(websocket),
    )
    await _send(websocket, ToolResultMessage(data=ToolResultData(envelope=envelope)))


def _make_tool_approval_callback(websocket: WebSocket) -> ToolApprovalCallback:
    """Bridge the transport-agnostic Tool Manager to the shared WS
    approval primitive. Fail secure: only an explicit "approved" returns
    True; timeout, denial, malformed reply, and disconnect all return
    False so the tool does NOT run (SECURITY.md §2/§22).
    """

    async def approve(request: ToolApprovalRequest) -> bool:
        approval_message = ApprovalRequestMessage(
            data=ApprovalRequestData(
                kind="tool_execution",
                title=f"{request.tool}: {request.operation}",
                reason=request.reason,
                detail=request.target,
            )
        )
        outcome = await request_approval(
            websocket, approval_message, timeout_seconds=_APPROVAL_TIMEOUT_SECONDS
        )
        return outcome == "approved"

    return approve


# ---------------------------------------------------------------------------
# Direct system audio output (Phase 7.1)
# ---------------------------------------------------------------------------


async def _handle_speak_request(
    websocket: WebSocket, request: SpeakRequestData, *, voice: IVoice
) -> None:
    """Synthesizes and plays ``request.text`` through the backend's own
    audio output, forwarding each real band-level reading live so the
    HUD's central visualization can react to it — replacing the old
    REST ``/synthesize`` + client-side ``<audio>`` playback flow.
    ``SynthesisError`` (e.g. the TTS service unreachable) is reported as a
    normal error message, never a crash; ``speech_done`` is always sent so
    the HUD's SPEAKING state never gets stuck on.
    """
    try:
        async for levels in voice.speak_and_play(request.text, language=request.language):
            await _send(websocket, AudioLevelMessage(data=AudioLevelData(levels=levels)))
    except SynthesisError as exc:
        error = ErrorMessage(data=ErrorMessageData(code="TTS_FAILED", message=str(exc)))
        await _send(websocket, error)
    finally:
        await _send(websocket, SpeechDoneMessage())


# ---------------------------------------------------------------------------
# Chat path (2A/2A2)
# ---------------------------------------------------------------------------


async def _handle_chat_message(
    websocket: WebSocket,
    request: ChatWSRequest,
    *,
    providers: dict[str, ILLMProvider],
    budgets: dict[str, BudgetGuard],
    memory: IConversationMemory,
    orchestrator: AgentOrchestrator,
    session_id: str,
) -> None:
    """A natural-language turn, driven by the Agent layer (2E).

    Flow: pick the provider (2A2's keyword router + provider-switch approval,
    unchanged) -> run the Agent's non-streaming decide/act loop -> if it used
    NO tool, fall back to the normal streamed reply so plain conversation still
    streams token-by-token (the extra decision call is the accepted cost);
    if it DID act, deliver the model's final answer. Tool results are surfaced
    live as the loop runs, and every tool call goes through the same governance
    as a human /tool — the Agent adds no authority.
    """
    logger.info("chat message received", extra={"event": "ChatMessageReceived"})
    user_message = request.data.message

    provider_name, notice = await _select_provider(websocket, user_message)
    provider = providers[provider_name]
    budget = budgets[provider_name]

    await _send(websocket, StartMessage(data=StartMessageData(notice=notice)))

    async def _surface(invocation: ToolInvocation) -> None:
        # Show the owner each governed tool result live, as the loop runs.
        await _send(
            websocket, ToolResultMessage(data=ToolResultData(envelope=dict(invocation.envelope)))
        )

    try:
        outcome = await orchestrator.run_turn(
            user_message=user_message,
            history=await memory.get_history(session_id),
            provider=provider,
            budget=budget,
            # An agent-proposed L2/L3 action prompts the owner exactly like a
            # human /tool does — the agent proposing it does NOT pre-approve it.
            approval_callback=_make_tool_approval_callback(websocket),
            on_tool_result=_surface,
        )

        if outcome.kind is AgentOutcomeKind.CONVERSATIONAL:
            # No tool was needed: stream a real streamed reply (Option B). This
            # reads history and appends the user+assistant turns itself.
            await _stream_reply_to_ws(
                websocket,
                provider=provider,
                provider_name=provider_name,
                budget=budget,
                memory=memory,
                session_id=session_id,
                user_message=user_message,
            )
        else:
            # ACTED or HALTED: the tool-selection step is non-streaming, so the
            # model's final answer is delivered as one message. Memory is
            # appended here (stream_reply isn't in play on this path).
            final_text = outcome.text or "(no further response)"
            await _send(websocket, TokenMessage(data=TokenMessageData(text=final_text)))
            await memory.append_turn(session_id, "user", user_message)
            await memory.append_turn(session_id, "assistant", final_text)
            await _send(
                websocket,
                DoneMessage(
                    data=DoneMessageData(
                        provider=provider_name,
                        usage=UsageData(
                            input_tokens=outcome.usage.input_tokens,
                            output_tokens=outcome.usage.output_tokens,
                        ),
                        finish_reason=(
                            LLMFinishReason.COMPLETE
                            if outcome.kind is AgentOutcomeKind.ACTED
                            else LLMFinishReason.OTHER
                        ),
                    )
                ),
            )
    except (LLMProviderError, BudgetExceededError) as exc:
        _, code = status_and_code_for(exc)
        message = exc.reason if isinstance(exc, BudgetExceededError) else str(exc)
        await _send(websocket, ErrorMessage(data=ErrorMessageData(code=code, message=message)))


async def _select_provider(websocket: WebSocket, user_message: str) -> tuple[str, str | None]:
    """Classify the message and, if it looks coding-flavored, ask the owner
    whether to switch to Claude (2A2, unchanged). Returns the chosen provider
    name and an optional notice to show. A timeout falls back to Gemini
    leniently (opposite of the tool path's fail-secure denial — same approval
    primitive, deliberately different interpretation).
    """
    decision = classify(user_message)
    if decision.provider != SUGGESTED_PROVIDER or decision.reason is None:
        return decision.provider, None

    approval_message = ApprovalRequestMessage(
        data=ApprovalRequestData(
            kind="provider_switch",
            title=f"Switch to {SUGGESTED_PROVIDER}?",
            reason=decision.reason,
            detail=user_message[:200],
        )
    )
    outcome = await request_approval(
        websocket, approval_message, timeout_seconds=_APPROVAL_TIMEOUT_SECONDS
    )
    if outcome == "approved":
        return SUGGESTED_PROVIDER, None
    if outcome == "timed_out":
        return DEFAULT_PROVIDER, (
            f"Approval timed out after {_APPROVAL_TIMEOUT_SECONDS:.0f}s — using Gemini instead."
        )
    return DEFAULT_PROVIDER, None


async def _stream_reply_to_ws(
    websocket: WebSocket,
    *,
    provider: ILLMProvider,
    provider_name: str,
    budget: BudgetGuard,
    memory: IConversationMemory,
    session_id: str,
    user_message: str,
) -> None:
    """Stream a plain conversational reply to the WS (2A path, extracted). Used
    when the Agent decided no tool was needed. Appends memory itself.

    ``enforce_request_limit=False``: the Agent's non-streaming decision pass
    already consumed this turn's per-minute rate slot; this streamed
    continuation records its tokens but must not count the same user turn as a
    second request (that would halve the conversational rate limit — found live
    when it hung the Claude budget test). The extra token/latency cost of the
    second call is the accepted price of streaming plain conversation (Q1).
    """
    async with aclosing(
        stream_reply(
            provider=provider,
            budget=budget,
            memory=memory,
            session_id=session_id,
            user_message=user_message,
            enforce_request_limit=False,
        )
    ) as chunks:
        async for chunk in chunks:
            if chunk.done:
                usage = chunk.usage
                await _send(
                    websocket,
                    DoneMessage(
                        data=DoneMessageData(
                            provider=provider_name,
                            usage=UsageData(
                                input_tokens=usage.input_tokens if usage else 0,
                                output_tokens=usage.output_tokens if usage else 0,
                            ),
                            finish_reason=chunk.finish_reason or LLMFinishReason.OTHER,
                        )
                    ),
                )
            elif chunk.text:
                await _send(websocket, TokenMessage(data=TokenMessageData(text=chunk.text)))


def _invalid_message(detail: str) -> ErrorMessage:
    return ErrorMessage(
        data=ErrorMessageData(code="INVALID_MESSAGE", message=f"Could not parse; {detail}")
    )


async def _send(websocket: WebSocket, message: _ServerMessage) -> None:
    """Send one protocol message as JSON text. Callers that abandon a
    stream because this raises (client already gone) rely on the
    surrounding ``aclosing()`` to cancel the in-flight provider call.
    """
    await websocket.send_text(message.model_dump_json())


def build_cowork_router(zones: Sequence[CoworkManager]) -> APIRouter:
    """The Cowork Zone's read-only observation surface (COWORK_ZONE.md §15).

    Read-only by design in Phase 0: lanes, board and timeline, with no
    approve and no kill switch. §15 specifies those command surfaces, but
    the autonomy and approval machinery they would drive does not exist
    yet, and a button that appears to halt a zone but cannot is worse
    than no button.

    Paths carry the ``/api/v1`` prefix API_SPECIFICATION.md §6 mandates
    and every other route here uses. The phase brief wrote them without
    the version segment; matching the specification and the surrounding
    code seemed better than one unversioned island.

    Zones are passed in as already-constructed managers — the composition
    root owns construction, and this factory only reads (routers never
    resolve services themselves).
    """
    router = APIRouter(prefix="/api/v1/cowork", tags=["cowork"])
    def by_id() -> dict[str, CoworkManager]:
        # Rebuilt per request rather than captured once: a manager has no
        # zone id until initialize() has run, and this router may be
        # constructed before the lifespan startup that initializes it.
        return {
            manager.zone_id: manager for manager in zones if manager.zone_id is not None
        }

    def _summary(state: ZoneState) -> ZoneSummary:
        return ZoneSummary(
            id=state.id,
            name=state.name,
            status=str(state.status),
            kill_switch=state.kill_switch,
            paused_reason=state.paused_reason,
        )

    def _resolve(zone_id: str) -> CoworkManager:
        manager = by_id().get(zone_id)
        if manager is None:
            raise HTTPException(status_code=404, detail="Zone not found.")
        return manager

    @router.get("/zones", response_model=ApiResponse[ZoneListResponse])
    async def list_zones() -> ApiResponse[ZoneListResponse]:
        summaries: list[ZoneSummary] = []
        for manager in zones:
            status = await manager.status()
            if isinstance(status, ErrorResult):
                # A zone that never initialized has no row to report. It
                # is skipped rather than faked with placeholders, so the
                # list reflects zones that actually exist.
                logger.warning(
                    "zone unavailable for listing",
                    extra={
                        "event": "CoworkZoneUnavailable",
                        "zone": manager.zone_name,
                        "code": status.code,
                    },
                )
                continue
            summaries.append(_summary(status.value.state))
        return ApiResponse(data=ZoneListResponse(zones=summaries))

    @router.get("/zones/{zone_id}/status", response_model=ApiResponse[ZoneStatusResponse])
    async def zone_status(zone_id: str) -> ApiResponse[ZoneStatusResponse]:
        manager = _resolve(zone_id)
        status = await manager.status()
        if isinstance(status, ErrorResult):
            raise HTTPException(status_code=503, detail=status.message)
        snapshot = status.value
        payload = ZoneStatusResponse(
            zone=_summary(snapshot.state),
            board={str(status_key): count for status_key, count in snapshot.board.counts.items()},
            members=[
                MemberSummary(
                    agent_name=member.agent_name,
                    capabilities=list(member.capabilities),
                    permission_scopes=list(member.permission_scopes),
                    enabled=member.enabled,
                )
                for member in snapshot.members
            ],
            held_locks=[
                SurfaceLockSummary(
                    surface_key=lock.surface_key,
                    holder_agent=lock.holder_agent,
                    acquired_at=lock.acquired_at,
                    expires_at=lock.expires_at,
                )
                for lock in snapshot.held_locks
            ],
            accepting_work=snapshot.accepting_work,
        )
        return ApiResponse(data=payload)

    @router.get("/zones/{zone_id}/tasks", response_model=ApiResponse[ZoneTasksResponse])
    async def zone_tasks(
        zone_id: str, status: str | None = None, limit: int = 100
    ) -> ApiResponse[ZoneTasksResponse]:
        manager = _resolve(zone_id)
        try:
            filter_status = TaskStatus(status) if status else None
        except ValueError as exc:
            # A bad filter is the caller's mistake, and naming the legal
            # values costs nothing at the point of failure.
            legal = ", ".join(sorted(member.value for member in TaskStatus))
            raise HTTPException(
                status_code=422, detail=f"Unknown task status. Expected one of: {legal}."
            ) from exc
        tasks = await manager.board.list_tasks(
            zone_id, status=filter_status, limit=max(1, min(limit, 500))
        )
        items = [
            TaskSummary(
                id=task.id,
                task_type=str(task.task_type),
                status=str(task.status),
                priority=int(task.priority),
                attempt_count=task.attempt_count,
                max_attempts=task.max_attempts,
                correlation_id=task.correlation_id,
                dedupe_key=task.dedupe_key,
                lease_owner=task.lease_owner,
                lease_expires_at=task.lease_expires_at,
                available_at=task.available_at,
                created_at=task.created_at,
                updated_at=task.updated_at,
            )
            for task in tasks
        ]
        return ApiResponse(data=ZoneTasksResponse(zone_id=zone_id, count=len(items), tasks=items))

    return router


def build_channel_router(channels: ChannelManager) -> APIRouter:
    """``GET /api/v1/cowork/channels`` — adapter health and capabilities (§13).

    Read-only, like the rest of the zone surface in this phase. There is
    deliberately no send-a-message endpoint: an HTTP route that posts to a
    real person's Telegram is a human-in-the-loop control surface, and
    §15's approval inbox is the design for that — it belongs with the
    approval machinery in a later phase, not ahead of it.

    Capabilities are served alongside health because the two answer one
    question: what can this channel do right now. A capability set with no
    health beside it says what an adapter promises without saying whether
    it can keep the promise.
    """
    router = APIRouter(prefix="/api/v1/cowork", tags=["cowork"])

    @router.get("/channels", response_model=ApiResponse[ChannelListResponse])
    async def list_channels() -> ApiResponse[ChannelListResponse]:
        reports = await channels.health()
        summaries: list[ChannelSummary] = []
        for channel in channels.channels:
            declared = channels.capabilities(channel)
            report = reports.get(channel)
            summaries.append(
                ChannelSummary(
                    channel=str(channel),
                    capabilities=sorted(
                        str(capability) for capability in
                        (declared.value if isinstance(declared, Ok) else frozenset())
                    ),
                    status=report.status if report is not None else HealthReport.UNHEALTHY,
                    checks=dict(report.checks) if report is not None else {},
                )
            )
        return ApiResponse(data=ChannelListResponse(count=len(summaries), channels=summaries))

    return router


def build_cowork_ws_router(events: IEventBus) -> APIRouter:
    """``/ws/cowork`` — a live stream of zone events (§15 timeline).

    Subscribes per connection to whole categories rather than to each
    event type, so a new event type added later reaches the UI without a
    change here (EVENT_SYSTEM.md §17 allows many subscribers per event).

    Two patterns, not one: the bus matches a single trailing ``*``, and
    ``cowork.*`` and ``channel.*`` are sibling roots. Phase 1 added the
    second, and §18's later phases add Content and Governance to the same
    tuple — the timeline is meant to be the whole zone's story, not the
    board's half of it.

    **Events are queued, not sent from the handler.** A bus subscriber
    that awaited a WebSocket write would make every publisher wait on the
    slowest connected browser — and ``publish()`` is awaited inside board
    transitions. The handler drops each event into a bounded queue and
    returns immediately; a sender task drains it. A client too slow to
    keep up loses the oldest events rather than stalling the zone, which
    is the right trade for a timeline: the board itself remains the state
    of record, and the panel can re-fetch it.
    """
    router = APIRouter(tags=["websocket"])

    @router.websocket("/ws/cowork")
    async def cowork_events(websocket: WebSocket) -> None:
        await websocket.accept()
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=256)

        async def enqueue(event: Event) -> None:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Oldest-out. Dropping the newest would leave the panel
                # permanently behind instead of merely gapped.
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(event)

        for pattern in ZONE_STREAM_PATTERNS:
            events.subscribe(pattern, enqueue)
        try:
            while True:
                event = await queue.get()
                await websocket.send_text(
                    CoworkEventMessage(
                        event_id=event.event_id,
                        event_type=event.event_type,
                        timestamp=event.timestamp,
                        source=event.source,
                        correlation_id=event.correlation_id,
                        trace_id=event.trace_id,
                        version=event.version,
                        payload=dict(event.payload),
                    ).model_dump_json()
                )
        except WebSocketDisconnect:
            logger.info("cowork websocket disconnected", extra={"event": "CoworkWsDisconnected"})
        except RuntimeError:
            # Same already-closed-transport race the /ws route documents.
            logger.info("cowork websocket closed mid-send", extra={"event": "CoworkWsClosed"})
        finally:
            # Unsubscribing here is what stops a closed connection's queue
            # from being filled forever by a bus that still holds a
            # reference to its handler.
            for pattern in ZONE_STREAM_PATTERNS:
                events.unsubscribe(pattern, enqueue)

    return router
