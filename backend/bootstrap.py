"""Composition root — the ONLY module in this codebase allowed to hold a
``ServiceRegistry`` instance or call ``resolve()`` on one.

Per ``backend/core/container.py``'s own module docstring ("no service
locator usage outside bootstrap"), no other module may construct a
``ServiceRegistry``. Everything downstream (routes, providers, budget
guards, conversation memory) receives its dependencies through
constructor injection or explicit factory-function arguments wired up
here — never by reaching into this module to pull a service out on
demand.

**Deviation from the Phase 1 brief, stated explicitly (carried forward):**
the lifespan closure is defined here, not in ``backend/main.py``, so
that module never needs to touch a ``ServiceRegistry`` directly.

**2A2 change — providers are no longer registered through
ServiceRegistry (deviation from 2A):** ``ServiceRegistry.register()``/
``resolve()`` model "the one concrete implementation of an interface" —
exactly what 2A's single Gemini provider was. Two NAMED,
simultaneously-available implementations of the same ``ILLMProvider``
interface, selected at runtime by the router
(``backend/services/router.py``), is a different concern: a lookup by
name, not a DI swap. Forcing that through a registry designed for the
other shape would need contortions (``DuplicateRegistrationError``
explicitly forbids registering two implementations against the same
interface) for no real benefit. Both providers are constructed directly
here instead — still the only place that does so, so "no service
locator outside bootstrap" still holds — and exposed as a plain
``dict[str, ILLMProvider]``, keyed by ``backend.services.router``'s own
``DEFAULT_PROVIDER``/``SUGGESTED_PROVIDER`` constants (the single
source of truth for provider names, referenced here rather than
re-declared). The ``ServiceRegistry`` itself is kept, still with
nothing registered, still driven through ``start_all()``/``stop_all()``
— same reasoning Phase 1 gave for keeping it non-empty of purpose even
when empty of registrations: proving the plumbing works.

Neither provider inherits ``IManager`` (see ``ILLMProvider``'s
docstring in ``backend/core/interfaces.py``), so ``registry.start_all()``
never calls their ``initialize()`` automatically — this module calls
``provider.initialize()`` on both, explicitly, during the lifespan's
startup phase.

``BudgetGuard`` (one per provider) and ``InMemoryConversationMemory``
are, as in 2A, constructed directly rather than registered — no
documented interface to register against, nothing else needs them
auto-wired as a constructor dependency.

``create_app()`` accepts an optional ``providers`` override — the ONLY
supported way to inject fake providers for tests (see
``tests/integration/test_chat_api.py``). Tests still call
``create_app()`` and never touch the registry themselves; they just
parameterize which providers it wires in, the same way a constructor
argument would.

**A provider failing to initialize does not crash the app** — found
live while verifying this phase with only a Gemini key configured (no
Anthropic key yet). See the lifespan closure below for the reasoning;
in short, Claude is optional and approval-gated by design, so it must
not be a hard requirement just to start the process.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from config.cowork import CoworkConfig, SeededPeer, load_cowork_config
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.agents import AgentOrchestrator
from backend.agents.telegram_agent import TelegramAgent
from backend.api.error_handlers import register_error_handlers
from backend.api.middleware import CorrelationIdMiddleware
from backend.api.routes import (
    build_audit_router,
    build_channel_router,
    build_chat_router,
    build_cowork_router,
    build_cowork_ws_router,
    build_health_router,
    build_knowledge_summary_router,
    build_memory_router,
    build_voice_router,
    build_workflow_router,
    build_ws_router,
)
from backend.claude_code.runner import RealClaudeCodeRunner
from backend.core.container import ServiceRegistry
from backend.core.interfaces import (
    ChannelName,
    IConversationStore,
    ILLMProvider,
    IManager,
    ITool,
    IVectorStore,
    IVoice,
    PeerTier,
    TaskType,
)
from backend.core.result import ErrorResult
from backend.events.bus import InProcessEventBus
from backend.managers.channels.adapters.telegram_bot_adapter import TelegramBotAdapter
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.channels.rate_limit import TokenBucket
from backend.managers.channels.repositories import MessageRepository, ThreadRepository
from backend.managers.cowork.cowork_manager import CoworkManager
from backend.managers.cowork.models import ZoneRunState
from backend.managers.cowork.repositories import (
    ApprovalRepository,
    AuditRepository,
    GuardrailEventRepository,
    PeerTierRepository,
    SurfaceLockRepository,
    TaskRepository,
    ZoneRepository,
)
from backend.managers.cowork.surface_lock import SurfaceLockManager
from backend.managers.cowork.worker import EchoAgent, ObserverAgent, ZoneWorker
from backend.managers.cowork.zone_board import ZoneBoard
from backend.managers.database import DatabaseManager
from backend.managers.knowledge_manager import KnowledgeManager
from backend.managers.memory_manager import MemoryManager
from backend.managers.tool_manager import ToolManager
from backend.managers.vector_store import VectorStore
from backend.managers.voice_manager import VoiceManager
from backend.managers.workflow_manager import WorkflowManager
from backend.memory.persistent import SqliteConversationMemory
from backend.providers.anthropic import AnthropicProvider
from backend.providers.gemini import GeminiProvider
from backend.providers.gemini_search import GeminiWebSearch
from backend.providers.gemini_stt import GeminiSpeechToText
from backend.providers.gemini_tts import GeminiCharonTTS
from backend.providers.gemini_vision import GeminiVision
from backend.security.audit import AuditLog
from backend.security.blocklist import PROJECT_ROOT, PathValidator
from backend.security.credentials import KeychainCredentialResolver
from backend.services.autonomy import AutonomyPolicyService, ShadowEvaluator
from backend.services.budget import BudgetGuard
from backend.services.channel_inbound import ChannelInboundService, TelegramPollingLoop
from backend.services.context import ContextRetriever
from backend.services.control_commands import ControlCommandService
from backend.services.guardrails import (
    CommitmentGuard,
    DisclosureGuard,
    DuplicateGuard,
    GuardrailService,
    PIIGuard,
    PromptInjectionGuard,
    QuotaGuard,
    SecretLeakGuard,
    SentimentGuard,
    TopicDenylistGuard,
)
from backend.services.router import DEFAULT_PROVIDER, SUGGESTED_PROVIDER
from backend.services.vault_sync import VaultSync
from backend.services.voice_broadcast import VoiceBroadcast
from backend.services.voice_service import VoiceService
from backend.tools.claude_code import ClaudeCodeTool
from backend.tools.filesystem import FilesystemReadTool, FilesystemWriteTool
from backend.tools.knowledge import IndexKnowledgeTool, SaveNoteTool, SearchKnowledgeTool
from backend.tools.memory import RecallFactsTool, RememberFactTool
from backend.tools.screen import SeeScreenTool
from backend.tools.terminal import TerminalTool
from backend.tools.web import SearchWebTool

# Durable storage lives here by default (Phase 3). SQLite, single file, no
# server — the deliberate DATABASE.md §18 deviation, isolated behind the
# Database Manager. Injectable (tests point it at a temp file).
_DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "jarvis.db"
_DEFAULT_AUDIT_PATH = PROJECT_ROOT / "logs" / "audit" / "audit.log"
# Vector store (Phase 3B): embedded Qdrant, on-disk, no server — see
# backend/managers/vector_store.py for the feasibility verification behind
# this choice. The model cache is a plain asset cache (content-addressed by
# model name), safe to share between the real app and test runs.
_DEFAULT_QDRANT_PATH = PROJECT_ROOT / "data" / "qdrant"
_DEFAULT_MODEL_CACHE_PATH = PROJECT_ROOT / "data" / "models"

logger = logging.getLogger(__name__)

# Scoped explicitly to the Tauri dev server origin (frontend/vite.config.ts
# pins port 1420) and the Tauri production webview origin — never a
# wildcard, per Phase 1's explicit instruction (re-verified as still
# correctly scoped in the Phase 2A Task 0 audit).
_ALLOWED_ORIGINS = ["http://localhost:1420", "tauri://localhost"]


@dataclass(frozen=True, slots=True)
class _CoworkSeed:
    """Startup seeding for the autonomy stack.

    Two things have to exist before the zone can do anything useful, and
    neither can be created on demand later:

      * **the owner's thread.** Outbound refuses to send into a thread
        that has never received a message (Phase 1, deliberately — this
        phase replies, it does not open conversations). The owner's chat
        is the one exception: it is where every draft is delivered, and
        waiting for the owner to message their own bot first would mean a
        fresh install silently swallows the first draft.
      * **the peer tier rows.** §7.3 point 1 requires an explicit row,
        and nothing auto-creates one. Configuration is where the owner
        grants them, so startup is where the grant is written.

    Seeding is idempotent and never overwrites: a tier is the owner's to
    grant and the measured shadow state is the evaluator's to write, so a
    restart must change neither.
    """

    zone: CoworkManager
    threads: ThreadRepository
    peers: PeerTierRepository
    owner_chat_id: str | None
    seeded_peers: tuple[SeededPeer, ...]
    shadow: ShadowEvaluator

    async def apply(self) -> None:
        zone_id = self.zone.zone_id
        if zone_id is None:
            return
        if self.owner_chat_id:
            await self.threads.ensure(
                zone_id=zone_id,
                channel=ChannelName.TELEGRAM,
                external_thread_id=self.owner_chat_id,
                peer_id=self.owner_chat_id,
                peer_display_name="owner",
            )
        for peer in self.seeded_peers:
            record = await self.peers.seed(
                zone_id=zone_id,
                channel=peer.channel,
                peer_id=peer.peer_id,
                tier=PeerTier(peer.tier),
                notes=peer.notes or None,
            )
            # Starting the clock is part of granting Tier A. Without it
            # shadow_until stays NULL, shadow_complete is permanently
            # False, and a peer the owner whitelisted could never become
            # autonomous — a safe failure, and still a broken mechanism.
            # start_shadow is a no-op on a peer that already has one, so
            # a restart does not extend the period.
            await self.shadow.start_shadow(record)


OWNER_CHAT_ID_ENV = "JARVIS_TELEGRAM_OWNER_CHAT_ID"
PEERS_ENV = "JARVIS_TELEGRAM_PEERS"


def _seeded_peers(configured: tuple[SeededPeer, ...]) -> tuple[SeededPeer, ...]:
    """The whitelist, from the environment if it is set there.

    Same reasoning as the owner's chat id, applied to the same kind of
    value: a peer entry is somebody's Telegram chat id, and a value
    committed to a repository stays in it. It is configuration in every
    sense §7.3 point 1 means — an explicit grant, never created by code —
    it simply arrives per-installation.

    That also keeps lock 3 (SECURITY.md §6d) shut in what is committed: a
    checkout with no environment has an empty whitelist, every peer
    resolves to UNKNOWN, and nothing can exceed L1.

    Format: ``chat_id:TIER`` entries separated by commas, e.g.
    ``JARVIS_TELEGRAM_PEERS="8588116597:A,123456:B"``. A malformed entry
    is skipped with a warning rather than crashing startup — but it is
    warned about loudly, because a whitelist that silently lost a row
    would look like the whitelist working.
    """
    raw = os.environ.get(PEERS_ENV, "").strip()
    if not raw:
        return configured

    seeded: list[SeededPeer] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        peer_id, _, tier = entry.partition(":")
        peer_id, tier = peer_id.strip(), tier.strip().upper()
        if not peer_id or tier not in {"A", "B"}:
            logger.warning(
                "ignoring malformed peer entry",
                extra={"event": "CoworkPeerSeedMalformed", "entry": entry},
            )
            continue
        seeded.append(
            SeededPeer(
                channel=str(ChannelName.TELEGRAM),
                peer_id=peer_id,
                tier=tier,
                notes=f"seeded from {PEERS_ENV}",
            )
        )
    return tuple(seeded)


def _owner_chat_id(configured: str | None) -> str | None:
    """The owner's chat id, from the environment if it is set there.

    Kept out of the committed configuration deliberately: it is one
    person's Telegram chat id — an identifier rather than a secret
    (SECURITY.md §6b), but a personal one, and anything committed to a
    repository stays in it. Supplying it per-installation also makes the
    committed default the safe one, because a checkout with no
    environment set opens only lock 1 and runs observe-only
    (SECURITY.md §6d).

    Blank is treated as unset rather than as an empty owner, so
    ``export JARVIS_TELEGRAM_OWNER_CHAT_ID=`` disables the owner-facing
    half instead of wiring an agent that delivers into nowhere.
    """
    from_env = os.environ.get(OWNER_CHAT_ID_ENV, "").strip()
    if from_env:
        return from_env
    return configured


def _halt_check(zone: CoworkManager) -> Callable[[], bool]:
    """The agent's pre-send kill-switch check, bound to one zone.

    A named factory rather than a lambda in the constructor call: a
    lambda closing over a loop variable is the classic way to hand every
    agent the last zone's switch, and this is a control that must not be
    subtly wrong.
    """
    return lambda: zone.outbound_halted


def _audit_hmac_key() -> bytes | None:
    """Fetch the audit HMAC key from the keychain (2D). Degrades to a
    keyless (SHA-256) chain if the keychain is unavailable — same
    philosophy as an optional provider failing to initialize: the app
    must still start. The MCP server reads the same keychain entry, so a
    real run keys both writers consistently.
    """
    try:
        from backend.security.secrets import get_or_create_hmac_key

        return get_or_create_hmac_key()
    except Exception:
        logger.warning(
            "audit HMAC key unavailable; falling back to a keyless (SHA-256) chain",
            extra={"event": "AuditHmacKeyUnavailable"},
        )
        return None


def create_app(
    *,
    providers: dict[str, ILLMProvider] | None = None,
    tool_manager: ToolManager | None = None,
    conversation_memory: IConversationStore | None = None,
    db_path: Path | None = None,
    vector_store: IVectorStore | None = None,
    voice_manager: IVoice | None = None,
    #: Phase 11: opens the microphone for the life of the process. Default
    #: True so a real app listens without being asked to; every test leaves
    #: it off implicitly by injecting a voice_manager, and this flag exists
    #: for the one case that does not — a real-ish app that must not grab
    #: the device.
    wake_word_enabled: bool = True,
    #: Phase 2a: lets a test exercise the autonomy wiring, which is
    #: otherwise unreachable — Telegram ships disabled, so the default
    #: startup path never constructs the agent, the guardrails or the
    #: control plane. Wiring that only runs in production is wiring
    #: nobody has run.
    cowork_config: CoworkConfig | None = None,
) -> FastAPI:
    """Build and return the fully configured FastAPI application.

    This is the one function anything outside this module is allowed to
    call — the registry, providers, budget guards, storage, memory, the
    lifespan closure, middleware, and routers all stay private to this
    composition root.

    ``providers`` / ``tool_manager``: as before — injectable for hermetic
    tests; only this root ever constructs them, and the hard blocklist is
    never injectable.

    ``conversation_memory`` (Phase 3, extended 4): if omitted, the durable
    SQLite stack is built (Database Manager + SQLite conversation store +
    Memory Manager + memory tools + Knowledge Manager + knowledge tools). A
    test that doesn't exercise persistence may inject an
    ``InMemoryConversationMemory`` here to skip the database entirely — the
    SAME chat path runs against either, which is the proof the persistence
    swap is a true drop-in. Skipping the database means no fact memory AND
    no knowledge base (both need it) — fine for chat-only hermetic tests.

    ``db_path`` (Phase 3): where the SQLite file lives; defaults to the real
    data path. Tests point it at a temp file for an isolated, real database.

    ``vector_store`` (Phase 3B): if omitted AND ``conversation_memory`` is
    also omitted, the real Qdrant-embedded ``VectorStore`` is constructed
    (loading the local embedding model). Tests that want fact memory without
    paying the model-load cost inject a ``FakeVectorStore`` here instead —
    same injection pattern as ``providers``/``tool_manager``. Ignored when
    ``conversation_memory`` is supplied (no database means no fact memory
    regardless).

    ``voice_manager`` (Phase 6): if omitted, a real ``VoiceManager`` is
    constructed unconditionally (voice needs no database — it is a stateless
    audio<->text transport, unlike fact memory/knowledge/workflows). Tests
    that don't want to pay the STT model's load cost inject a fake here —
    same injection pattern as everything else above.
    """
    registry = ServiceRegistry()

    if providers is None:
        providers = {
            DEFAULT_PROVIDER: GeminiProvider(),
            SUGGESTED_PROVIDER: AnthropicProvider(),
        }
    budgets = {name: BudgetGuard(name) for name in providers}

    # One HMAC-keyed audit log for the whole app (2D) — a single hash chain
    # covering tool actions AND memory writes. Built once and shared, so the
    # Memory Manager and the default tools append to the same chain.
    audit_log = AuditLog(_DEFAULT_AUDIT_PATH, hmac_key=_audit_hmac_key())

    # Durable storage stack (Phase 3, extended 3B/4). The Database Manager is
    # the ONLY SQL engine touch point; the Vector Store (backend/managers/
    # vector_store.py) is the ONLY vector-engine/embedding-model touch point,
    # now hosting TWO collections ("memory", "knowledge") behind the same
    # engine/model. All three are registered before the ToolManager so
    # start_all() initializes them (DB, then Vector Store, then the Memory
    # and Knowledge Managers that depend on both) before everything else.
    memory_manager: MemoryManager | None
    knowledge_manager: KnowledgeManager | None
    # Captured for the Workflow Manager (Phase 5), constructed after the
    # ToolManager it schedules through. None in the injected-memory branch
    # (no DB ⇒ no durable schedule ⇒ no automation), same as fact memory.
    database: DatabaseManager | None = None
    if conversation_memory is None:
        database = DatabaseManager(db_path or _DEFAULT_DB_PATH)
        registry.register_instance(DatabaseManager, database)
        conversation_store: IConversationStore = SqliteConversationMemory(database)

        if vector_store is None:
            vectors: IVectorStore = VectorStore(_DEFAULT_QDRANT_PATH, _DEFAULT_MODEL_CACHE_PATH)
            # Registered under its CONCRETE type (like DatabaseManager/
            # MemoryManager below) — register_instance's isinstance check
            # rejects an abstract interface as the key, and nothing resolves
            # this from the registry regardless; it's purely so start_all()/
            # stop_all() calls initialize()/shutdown() on the real client +
            # embedding model. An injected (test) vector store skips this —
            # a fake holds no real resources and needs no registry lifecycle.
            registry.register_instance(VectorStore, vectors)
        else:
            vectors = vector_store

        memory_manager = MemoryManager(database, vectors, audit_log)
        # Registered under its concrete type (like the Database/Tool managers)
        # purely for the start_all()/stop_all() lifecycle — nothing resolves it
        # from the registry; bootstrap wires it into the memory tools by hand.
        registry.register_instance(MemoryManager, memory_manager)

        # Knowledge (Phase 4): a SEPARATE manager, a SEPARATE collection
        # ("knowledge") — never routed through MemoryManager, never stored as
        # a "fact" (KNOWLEDGE_SYSTEM.md §1). Shares the SAME DatabaseManager
        # and VectorStore instances (same engine, same embedding model).
        knowledge_manager = KnowledgeManager(database, vectors, audit_log)
        registry.register_instance(KnowledgeManager, knowledge_manager)
    else:
        # Injected in-memory store: no database, and thus no fact memory or
        # knowledge (both need the DB). Fine for chat-only hermetic tests.
        conversation_store = conversation_memory
        memory_manager = None
        knowledge_manager = None

    # The web-facing half of Gemini (Phase 12), kept separate from the
    # provider adapters for the same reason the STT and TTS ones are: it
    # holds the key so the governed tool does not have to. Built here
    # rather than inside the tool block so the lifespan can initialize it.
    web_search = GeminiWebSearch()
    vision = GeminiVision()

    # Tool subsystem (2B). One PathValidator (default hardcoded roots + hard
    # blocklist), the shared AuditLog, one ToolManager. Registered as an
    # IManager so it participates in start_all()/stop_all().
    if tool_manager is None:
        validator = PathValidator()
        grant_file = PROJECT_ROOT / "logs" / "claude_code" / "session_grant.json"
        tools: dict[str, ITool] = {}
        default_tools: list[ITool] = [
            FilesystemReadTool(validator),
            FilesystemWriteTool(validator),
            # The owner's own push path: a validated `git push` may use the
            # workspace's scoped keychain credential (2D). Still L2/approval,
            # still never main, still no --force.
            TerminalTool(allow_push_credentials=True),
            # The web tool (Phase 12): L0, the only tool that reaches
            # anything outside this machine. Constructed unconditionally —
            # initialize() below is tolerant of a missing key, and without
            # one every search returns a clean "unavailable" envelope
            # rather than the tool vanishing from the catalog and the model
            # silently going back to guessing about the present.
            SearchWebTool(web_search),
            # Eyes (Phase 12): L3, approval-gated every single time. The
            # only tool that sends content the owner did not choose — see
            # backend/tools/screen.py for why that is a different tier
            # from the web search directly above it.
            SeeScreenTool(vision),
            # The Claude Code tool (2D): L3, approval-gated.
            ClaudeCodeTool(
                runner=RealClaudeCodeRunner(),
                audit_log=audit_log,
                audit_path=_DEFAULT_AUDIT_PATH,
                grant_file=grant_file,
            ),
        ]
        # Memory tools (Phase 3): governed adapters over the Memory Manager
        # (the write arbiter). Present only when fact memory is available.
        if memory_manager is not None:
            default_tools.append(RememberFactTool(memory_manager))
            default_tools.append(RecallFactsTool(memory_manager))
        # Knowledge tools (Phase 4): governed adapters over the Knowledge
        # Manager — a separate write arbiter, never the Memory Manager.
        if knowledge_manager is not None:
            default_tools.append(IndexKnowledgeTool(knowledge_manager))
            default_tools.append(SearchKnowledgeTool(knowledge_manager))
            default_tools.append(SaveNoteTool(knowledge_manager))
        for tool in default_tools:
            tools[tool.name] = tool
        tool_manager = ToolManager(tools=tools, audit_log=audit_log)
    registry.register_instance(ToolManager, tool_manager)

    # Automation (Phase 5): an INTERNAL scheduler that runs the owner's
    # already-governed tools on a cadence. It reaches tools ONLY through the
    # SAME tool_manager above, so every scheduled action is governed
    # identically to a manual /tool — automation grants no new authority.
    # Registered AFTER the ToolManager (and the DB/Memory/Knowledge managers)
    # so start_all() has all of them initialized before the scheduler's first
    # tick. Needs the durable DB to persist the schedule across restarts, so —
    # like fact memory — it exists only when a real database is present.
    workflow_manager: WorkflowManager | None = None
    if database is not None:
        workflow_manager = WorkflowManager(database, tool_manager, audit_log)
        registry.register_instance(WorkflowManager, workflow_manager)

    # Cowork Zone (COWORK_ZONE.md Phase 0): the coordination layer. A
    # long-running, externally-triggered execution mode alongside the
    # Planner's request-scoped one — NOT a second orchestrator (§21.2):
    # it dispatches typed tasks to the agent that statically owns that
    # domain and does no reasoning at all.
    #
    # Constructed here rather than registered, for the reason this module
    # already gives for the providers: ServiceRegistry models "the one
    # implementation of an interface", and zones are a keyed collection —
    # one manager per configured zone, each with its own quotas,
    # watermarks and kill switch. It is also not an IManager (see
    # ICoworkZone's docstring: health()/status() collide), so start_all()
    # would not drive it anyway; the lifespan below initializes and
    # starts each zone explicitly.
    #
    # Needs the durable database — the board IS the state of record, and
    # a board that vanished on restart would fail its own exit criteria.
    # Zero external integrations in this phase: no channel, no LLM, no
    # n8n. The only member is the EchoAgent test double.
    event_bus = InProcessEventBus()
    cowork_zones: list[CoworkManager] = []
    cowork_workers: list[ZoneWorker] = []
    if database is not None:
        # Validated at startup (§16). A CoworkConfigError here stops the
        # process on purpose: a zone running on unchecked configuration is
        # worse than one that refuses to start.
        resolved_cowork = load_cowork_config(cowork_config)
        for zone_config in resolved_cowork.enabled_zones:
            manager = CoworkManager(
                config=zone_config,
                zones=ZoneRepository(database),
                board=ZoneBoard(
                    TaskRepository(database),
                    event_bus,
                    lease_seconds=zone_config.lease_seconds,
                ),
                locks=SurfaceLockManager(
                    SurfaceLockRepository(database),
                    ttl_seconds=zone_config.surface_lock_seconds,
                ),
                events=event_bus,
            )
            cowork_zones.append(manager)
            cowork_workers.append(ZoneWorker(manager, EchoAgent()))
            cowork_workers.append(ZoneWorker(manager, ObserverAgent()))

    # The channel layer (Phase 1). Constructed only alongside a zone —
    # inbound has nowhere to go without a board — and only when a channel
    # is actually enabled in configuration. A ChannelManager with no
    # adapters would answer every call with UNKNOWN_CHANNEL, which is
    # correct but pointless.
    #
    # Telegram is off by default (config/cowork.py). Enabling it without
    # a stored bot token is not fatal: the adapter resolves its credential
    # lazily and returns CREDENTIAL_UNAVAILABLE, so the app starts, the
    # health endpoint says why, and nothing else degrades. Same tolerance
    # the voice and vision subsystems already get for a missing key.
    channel_manager: ChannelManager | None = None
    telegram_adapter: TelegramBotAdapter | None = None
    telegram_loop: TelegramPollingLoop | None = None
    cowork_seed: _CoworkSeed | None = None
    cowork_commands: ControlCommandService | None = None
    if database is not None and cowork_zones:
        telegram_config = resolved_cowork.channels.telegram
        if telegram_config.enabled:
            telegram_adapter = TelegramBotAdapter(
                KeychainCredentialResolver(),
                credential_name=telegram_config.adapter,
            )
            channel_threads = ThreadRepository(database)
            channel_messages = MessageRepository(database)
            channel_manager = ChannelManager(
                adapters=[telegram_adapter],
                threads=channel_threads,
                messages=channel_messages,
                events=event_bus,
                limiters={
                    ChannelName.TELEGRAM: TokenBucket(
                        capacity=telegram_config.rate_limit.burst,
                        refill_per_second=telegram_config.rate_limit.per_second,
                    )
                },
            )
            # The autonomy stack (Phase 2a). Built only alongside a
            # Telegram channel, because nothing else can trigger it yet.
            zone = cowork_zones[0]
            peer_tiers = PeerTierRepository(database)
            approvals = ApprovalRepository(database)
            cowork_audit = AuditRepository(database, hmac_key=_audit_hmac_key())
            guardrail_events = GuardrailEventRepository(database)
            autonomy_config = resolved_cowork.autonomy
            guardrails_config = resolved_cowork.guardrails

            policy = AutonomyPolicyService(config=autonomy_config, peers=peer_tiers)
            shadow = ShadowEvaluator(
                config=autonomy_config,
                approvals=approvals,
                peers=peer_tiers,
                threads=channel_threads,
                events=event_bus,
            )
            # Order is §8's order. The injection gate runs first because
            # everything after it reasons about text an attacker may have
            # written.
            guardrails = GuardrailService(
                [
                    PromptInjectionGuard(),
                    SecretLeakGuard(),
                    PIIGuard(),
                    TopicDenylistGuard(autonomy_config.denylist_topics),
                    CommitmentGuard(),
                    SentimentGuard(),
                    DuplicateGuard(
                        channel_messages,
                        window_seconds=guardrails_config.duplicate_window_seconds,
                    ),
                    QuotaGuard(
                        channel_messages,
                        max_per_peer_hour=guardrails_config.max_outbound_per_peer_hour,
                        # §7.3 point 5's other two caps, from the zone's
                        # own quotas — declared since Phase 0 and, until
                        # now, read by nothing.
                        max_per_zone_hour=zone.config.quotas.max_outbound_per_hour,
                        max_per_zone_day=zone.config.quotas.max_outbound_per_day,
                    ),
                    # Last: see config/cowork.py's note on ordering.
                    DisclosureGuard(
                        autonomy_config.disclosure_footer,
                        enabled=autonomy_config.disclosure_enabled,
                    ),
                ]
            )
            owner_chat_id = _owner_chat_id(telegram_config.owner_chat_id)
            if owner_chat_id:
                cowork_commands = ControlCommandService(
                    zone=zone,
                    channels=channel_manager,
                    approvals=approvals,
                    audit=cowork_audit,
                    guardrail_events=guardrail_events,
                    shadow=shadow,
                    peers=peer_tiers,
                    autonomy=autonomy_config,
                    events=event_bus,
                    owner_chat_id=owner_chat_id,
                    recall_notice=autonomy_config.recall_notice,
                )
                cowork_workers.append(
                    ZoneWorker(
                        zone,
                        TelegramAgent(
                            provider=providers[DEFAULT_PROVIDER],
                            budget=budgets[DEFAULT_PROVIDER],
                            policy=policy,
                            guardrails=guardrails,
                            channels=channel_manager,
                            messages=channel_messages,
                            approvals=approvals,
                            audit=cowork_audit,
                            guardrail_events=guardrail_events,
                            events=event_bus,
                            config=autonomy_config,
                            owner_chat_id=owner_chat_id,
                            is_halted=_halt_check(zone),
                        ),
                    )
                )
            else:
                # Without an owner chat there is nowhere to deliver a
                # draft and nobody authorized to run a command, so the
                # agent is not wired at all. Inbound still flows to the
                # board and the observer; nothing about the channel layer
                # degrades. Logged loudly because the difference between
                # "drafting is off" and "drafting is broken" should not
                # have to be inferred from silence.
                logger.warning(
                    "telegram enabled without owner_chat_id: no agent, no control plane",
                    extra={"event": "CoworkTelegramOwnerMissing"},
                )
            telegram_loop = TelegramPollingLoop(
                adapter=telegram_adapter,
                service=ChannelInboundService(
                    channels=channel_manager,
                    zone=zone,
                    task_type=(
                        TaskType.TG_REPLY if owner_chat_id else TaskType.CHANNEL_INBOUND_OBSERVE
                    ),
                    commands=cowork_commands,
                ),
                poll_timeout=telegram_config.poll_timeout_seconds,
            )
            cowork_seed = _CoworkSeed(
                zone=zone,
                threads=channel_threads,
                peers=peer_tiers,
                owner_chat_id=owner_chat_id,
                seeded_peers=_seeded_peers(autonomy_config.peers),
                shadow=shadow,
            )

    # Voice (Phase 6): a stateless audio<->text TRANSPORT, not a new
    # pipeline — it knows nothing about chat/sessions/approval. A
    # transcript re-enters the SAME chat path a typed message uses; the
    # SAME approval mechanism already accepts a plain WS text reply
    # regardless of how the client produced it. Grants no new authority.
    # Needs no database, unlike Memory/Knowledge/Workflow.
    #
    # Registered under its CONCRETE type only when WE constructed the real
    # one (same reasoning as VectorStore above: register_instance's
    # isinstance check rejects a test double registered against the
    # concrete class) — an injected substitute (e.g. a hermetic test's
    # fake, to skip the real STT model load) is used as-is and simply
    # isn't added to the start_all()/stop_all() lifecycle, since it needs
    # no real init/teardown.
    #
    # The speaking engine (Phase 10) is constructed here and INJECTED: Charon
    # sits behind ``ITextToSpeech`` so the manager keeps its "touches no
    # credential store" property. Constructing does no I/O — the client is
    # built in the lifespan below, tolerantly, like every other keyed
    # component. An injected voice_manager (a test's fake) brings its own.
    voice: IVoice
    charon = GeminiCharonTTS()
    # Phase 11: the cloud EAR, injected on the same terms as the speaking
    # engine and for the same reason. It handles Uzbek only — the one
    # language faster-whisper provably cannot do (see gemini_stt.py).
    cloud_ear = GeminiSpeechToText()
    if voice_manager is None:
        voice = VoiceManager(_DEFAULT_MODEL_CACHE_PATH, charon, cloud_ear)
        registry.register_instance(VoiceManager, voice)
    else:
        voice = voice_manager

    # The Agent layer (Phase 2E) over the SAME tool_manager — an agent-proposed
    # call (including a memory write) goes through the identical governance as a
    # human /tool. Grants no new authority.
    # Retrieval before reasoning (Phase 12): every turn is preceded by a
    # search of fact memory + the owner's vault, so what Jarvis already
    # knows reaches the model without the model having to suspect it
    # exists. Both sources are optional; absent ones simply contribute
    # nothing. See backend/services/context.py.
    context_retriever = ContextRetriever(
        memory=memory_manager, knowledge=knowledge_manager
    )
    orchestrator = AgentOrchestrator(tool_manager, context=context_retriever)
    # The bridge between the process-wide voice loop and whatever HUDs are
    # connected (Phase 11). Constructed here because both ends need it and
    # neither owns the other: the loop has no connection, the connection
    # has no loop.
    voice_broadcast = VoiceBroadcast()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await registry.start_all()
        # Each provider is initialized independently (return_exceptions=True)
        # rather than one asyncio.gather() that fails the whole app if ANY
        # provider's key is missing. Found live, running the real app with
        # only Gemini configured: Claude is meant to be optional and
        # approval-gated (never used without an explicit per-request "yes")
        # — it must not be a hard requirement just to start the process at
        # all. A provider that fails here still gets fully constructed;
        # every later call to it raises LLMProviderUnavailableError (see
        # GeminiProvider/AnthropicProvider._require_client()), which
        # /health already reports as "unhealthy" and the WS/REST error
        # handlers already turn into a clean error response — no special
        # casing needed anywhere else for "this provider was never configured."
        results = await asyncio.gather(
            *(provider.initialize() for provider in providers.values()),
            return_exceptions=True,
        )
        for name, result in zip(providers, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "provider failed to initialize; it will report unhealthy "
                    "and reject requests until fixed",
                    extra={
                        "event": "ProviderInitializeFailed",
                        "provider": name,
                        "error": str(result),
                    },
                )
        # Web search (Phase 12). Its own initialize() already swallows a
        # missing key and leaves is_available False, so there is nothing to
        # catch here — an unusable search reports itself at call time
        # instead of at startup.
        await web_search.initialize()
        await vision.initialize()

        # Zones come up in their persisted state: initialize() restores the
        # row (including a pause and its reason, and a set kill switch),
        # and only a zone that was not paused or killed is started. §7.3
        # item 6 is explicit that a restart must not silently resume
        # autonomy, so nothing here forces a zone to RUNNING.
        for zone_manager in cowork_zones:
            initialized = await zone_manager.initialize()
            if isinstance(initialized, ErrorResult):
                logger.warning(
                    "cowork zone failed to initialize",
                    extra={
                        "event": "CoworkZoneInitFailed",
                        "zone": zone_manager.zone_name,
                        "error": initialized.message,
                    },
                )
                continue
            if initialized.value.status is ZoneRunState.INITIALIZED:
                await zone_manager.start()
            elif initialized.value.status is ZoneRunState.RUNNING:
                # Already running from a previous process: restart the
                # sweeper without re-publishing a started event.
                await zone_manager.resume_after_restart()
        for zone_worker in cowork_workers:
            await zone_worker.start()
        if cowork_seed is not None:
            # After the zones are initialized (a zone has no id before
            # that) and before polling starts (the first inbound must
            # find its tier row already written).
            await cowork_seed.apply()
        if telegram_loop is not None:
            # Started after the zones, because the first update it
            # receives is submitted to a board that must already exist.
            await telegram_loop.start()

        # The speaking voice (Phase 10), same tolerance and for the same
        # reason: a missing Gemini key must not stop the app from starting.
        # It reports unhealthy via health() and every utterance raises
        # SynthesisError until fixed — the assistant runs, silently. Skipped
        # entirely when a test injected its own voice manager, so a hermetic
        # run never reaches the OS keychain.
        if voice_manager is None:
            try:
                await charon.initialize()
            except Exception as exc:  # noqa: BLE001 - tolerant startup, mirrors providers
                logger.warning(
                    "speech engine failed to initialize; the assistant will not speak until fixed",
                    extra={"event": "SpeechEngineInitializeFailed", "error": str(exc)},
                )
            # The cloud ear (Phase 11), same tolerance again: without it the
            # assistant still hears English and Russian locally, it just
            # transcribes Uzbek badly — a degraded assistant beats one that
            # refuses to start.
            try:
                await cloud_ear.initialize()
            except Exception as exc:  # noqa: BLE001 - tolerant startup, mirrors providers
                logger.warning(
                    "cloud transcription failed to initialize; Uzbek speech will fall back "
                    "to the local model, which handles it poorly",
                    extra={"event": "CloudSttInitializeFailed", "error": str(exc)},
                )
        # The always-on ear (Phase 11). Started LAST, so a microphone that
        # cannot open cannot stop anything else from coming up, and only
        # for a real app — a test injecting its own voice manager never
        # opens a device. Failure is logged and the typed assistant runs on.
        voice_service: VoiceService | None = None
        if voice_manager is None and wake_word_enabled:
            voice_service = VoiceService(
                voice=voice,
                orchestrator=orchestrator,
                providers=providers,
                budgets=budgets,
                conversation=conversation_store,
                memory=memory_manager,
                broadcast=voice_broadcast,
                provider_name=DEFAULT_PROVIDER,
            )
            try:
                await voice_service.start()
            except Exception as exc:  # noqa: BLE001 - tolerant startup, mirrors providers
                logger.warning(
                    "wake-word listening unavailable; Jarvis will not respond to "
                    '"hey jarvis" until fixed',
                    extra={"event": "VoiceServiceStartFailed", "error": str(exc)},
                )
                voice_service = None

        # Obsidian is edited OUTSIDE this process, so the index has to be
        # brought to the vault rather than waiting for the vault to be
        # brought to it — see backend/services/vault_sync.py.
        vault_sync: VaultSync | None = None
        if knowledge_manager is not None:
            vault_sync = VaultSync(knowledge_manager)
            await vault_sync.start()

        try:
            yield
        finally:
            # Workers first, then zones: draining in-flight tasks needs the
            # board still reachable, and stopping the manager first would
            # leave a worker completing tasks against a shut-down sweeper.
            # Polling stops first, then workers, then zones: stop
            # accepting new inbound before draining what is in flight,
            # and keep the board reachable until the last worker is done.
            if telegram_loop is not None:
                await telegram_loop.stop()
            for zone_worker in cowork_workers:
                await zone_worker.stop()
            for zone_manager in cowork_zones:
                await zone_manager.shutdown()
            if telegram_adapter is not None:
                await telegram_adapter.aclose()
            if vault_sync is not None:
                await vault_sync.stop()
            if voice_service is not None:
                await voice_service.stop()
            # The speaking engine keeps one connection open ahead of the next
            # utterance (see gemini_tts._take_session); an idle socket must
            # not outlive the process that was warming it.
            await charon.aclose()
            await registry.stop_all()

    app = FastAPI(
        title="J.A.R.V.I.S",
        version="0.1.0",
        lifespan=lifespan,
    )
    register_error_handlers(app)

    # Middleware order matters: Starlette runs the most-recently-added
    # middleware outermost, so CorrelationIdMiddleware is added first
    # (every response, including CORS preflight, still gets a
    # correlation ID) and CORSMiddleware last (outermost, so it can
    # short-circuit preflight requests before anything else runs).
    app.add_middleware(CorrelationIdMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Phase 7: /health is enriched with each present Manager's OWN
    # health() — never a new endpoint, and a Manager absent from this
    # wiring (e.g. the hermetic in-memory conversation store) is simply
    # omitted, never faked as healthy.
    # cast: every concrete/fake IVoice in this codebase also implements
    # IManager (VoiceManager and FakeVoiceManager both do); the parameter
    # is typed IVoice because that's all the voice ROUTER needs, but the
    # health enrichment genuinely needs the IManager side of the same
    # object, not a different one.
    health_managers: dict[str, IManager] = {"voice": cast(IManager, voice)}
    if database is not None:
        health_managers["database"] = database
    if workflow_manager is not None:
        health_managers["workflow"] = workflow_manager
    if memory_manager is not None:
        health_managers["memory"] = memory_manager
    if knowledge_manager is not None:
        health_managers["knowledge"] = knowledge_manager

    app.include_router(build_health_router(providers, health_managers))
    app.include_router(build_chat_router(providers, budgets, conversation_store))
    app.include_router(
        build_ws_router(
            providers,
            budgets,
            conversation_store,
            conversation_store,
            tool_manager,
            orchestrator,
            voice,
            voice_broadcast,
        )
    )
    # The Phase 5 automation visibility surface — present only when a durable
    # DB (and thus the Workflow Manager) exists.
    if workflow_manager is not None:
        app.include_router(build_workflow_router(workflow_manager))
    app.include_router(build_voice_router(voice))
    # Phase 7: read-only HUD activity surfaces — present only when their
    # backing manager exists (both need the durable DB, same gating as
    # the tools/workflow surface above).
    if memory_manager is not None:
        app.include_router(build_memory_router(memory_manager))
    if knowledge_manager is not None:
        app.include_router(build_knowledge_summary_router(knowledge_manager))
    app.include_router(build_audit_router(_DEFAULT_AUDIT_PATH))
    # Read-only in this phase: lanes, board and timeline, no approve and no
    # kill switch (§15's command surfaces need machinery that does not
    # exist yet). The WS router is registered unconditionally — a bus with
    # no zones publishing is simply quiet, and the panel connecting to a
    # live-but-silent stream beats it failing to connect at all.
    if cowork_zones:
        app.include_router(build_cowork_router(cowork_zones))
    if channel_manager is not None:
        app.include_router(build_channel_router(channel_manager))
    app.include_router(build_cowork_ws_router(event_bus))

    # Exposed for tests and diagnostics only. Routers already hold their
    # dependencies by closure and never read this — it is not a service
    # locator, it is the composition root publishing what it built so an
    # integration test can drive a real zone through the real app rather
    # than rebuilding the wiring by hand and testing something else.
    app.state.cowork_zones = tuple(cowork_zones)
    app.state.cowork_workers = tuple(cowork_workers)
    app.state.channel_manager = channel_manager
    app.state.cowork_commands = cowork_commands
    app.state.event_bus = event_bus

    return app
