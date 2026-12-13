"""Core interface contracts.

Defines the lifecycle-bearing contracts runtime components implement:
``IManager`` (subsystem managers — Memory, Knowledge, Workflow, Tool,
Event, Configuration, Database, Security; see ARCHITECTURE.md §14),
``IService`` (application services; see SYSTEM_DESIGN.md §18),
``ILLMProvider`` (AI model providers; INTERFACES.md §5 / MODEL_PROVIDER.md
§5, added Phase 2A), and ``IConversationMemory`` (per-session dialogue
history; MEMORY.md §6, added Phase 2A). Method sets are copied verbatim
from the cited doc sections wherever the docs specify one exactly.

**Architectural decision — async lifecycle methods:** INTERFACES.md does
not state whether these methods are synchronous or asynchronous. This
module makes them ``async def``. Justification: SYSTEM_DESIGN.md §24
("Concurrency Model") states independent tasks may execute in parallel and
blocking operations should be minimized; §16 ("Async Operations") in
INTERFACES.md itself says long-running methods should support async
execution; and this milestone's requirements explicitly call for "async
startup/shutdown lifecycle support" in the Service Registry. Synchronous
lifecycle methods would be inconsistent with all three. This decision is
recorded here rather than silently assumed, per this project's
documentation-first process.

Interfaces use ``abc.ABC`` (not ``typing.Protocol``) so the Service
Registry can perform ``isinstance`` checks when deciding whether a
resolved singleton participates in the startup/shutdown lifecycle (see
``backend/core/container.py``), and so registration can validate that an
implementation genuinely subclasses the interface it is registered
against (dependency inversion enforcement, not just structural duck
typing).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
)
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Any, Literal

from backend.core.result import Result


class IManager(ABC):
    """Contract implemented by every subsystem Manager.

    See INTERFACES.md §15 ("Manager Interface") and ARCHITECTURE.md §14
    (Manager Layer). Managers isolate business logic from infrastructure;
    every manager follows this same lifecycle.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Perform startup work (open connections, warm caches, etc.)."""
        raise NotImplementedError

    @abstractmethod
    async def shutdown(self) -> None:
        """Perform graceful shutdown work (close connections, flush state)."""
        raise NotImplementedError

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        """Return a health status payload (see SYSTEM_DESIGN.md §19)."""
        raise NotImplementedError

    @abstractmethod
    async def reload(self) -> None:
        """Reload runtime-reloadable state without a full restart."""
        raise NotImplementedError

    @abstractmethod
    async def status(self) -> dict[str, Any]:
        """Return current operational status/metadata."""
        raise NotImplementedError


class IService(ABC):
    """Contract implemented by application services.

    See INTERFACES.md §16 ("Service Interface"). Services remain
    independent from implementations — e.g. the Service Registry itself
    is a service-layer component per SYSTEM_DESIGN.md §18.
    """

    @abstractmethod
    async def start(self) -> None:
        """Start the service."""
        raise NotImplementedError

    @abstractmethod
    async def stop(self) -> None:
        """Stop the service."""
        raise NotImplementedError

    @abstractmethod
    async def restart(self) -> None:
        """Restart the service (stop followed by start)."""
        raise NotImplementedError

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        """Return a health status payload."""
        raise NotImplementedError


# =============================================================================
# LLM Provider contract (Phase 2A)
# =============================================================================
#
# Normalized types below are the *only* vocabulary that may cross the
# provider boundary — no provider-native request/response shape, SDK
# exception class, or finish-reason string may leak past
# backend/providers/<provider>.py. This is what makes the next phase's
# second provider + Provider Router (MODEL_PROVIDER.md §7) a clean
# addition rather than a rewrite: nothing above this boundary may assume
# which provider it's talking to.

LLMRole = Literal["system", "user", "assistant"]


@dataclass(frozen=True, slots=True)
class LLMMessage:
    """One turn in a conversation, in the normalized shape every provider accepts."""

    role: LLMRole
    content: str


class LLMFinishReason(StrEnum):
    """Normalized completion reason — never a provider's native vocabulary
    (e.g. Gemini's ``STOP``/``MAX_TOKENS``/``SAFETY``/``RECITATION``/``OTHER``).
    """

    COMPLETE = "complete"
    MAX_TOKENS = "max_tokens"
    SAFETY = "safety"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Token accounting for one request, input and output counted separately
    (docs/MODEL_PROVIDER.md §15 "Monitoring" lists Token Usage as a required metric).
    """

    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """A complete, non-streamed generation result."""

    text: str
    usage: LLMUsage
    finish_reason: LLMFinishReason
    model: str = ""
    provider: str = ""
    """Which model actually produced this, and under which provider.

    Added for COWORK_ZONE.md §7.3 point 9, which requires every
    autonomous outbound to record "model, provider" in its audit row.
    Before this a caller had no way to know either: the model id is a
    module-private constant inside each provider, and asking the agent to
    name it would put a provider detail in the layer MODEL_PROVIDER.md
    §19 exists to keep provider-agnostic.

    Defaulted so the field is additive — every existing construction site
    and every test double stays valid, and a provider that has not been
    updated reports an empty string rather than a wrong one.
    """


@dataclass(frozen=True, slots=True)
class LLMChunk:
    """One increment of a streamed generation.

    ``text`` is the incremental delta for this chunk, not the accumulated
    text so far. Every chunk except the last has ``done=False`` and
    ``usage=None``/``finish_reason=None`` — token usage is generally only
    known once generation completes, even for a streaming call, so the
    final chunk (``done=True``) is the one that carries them.
    """

    text: str
    done: bool = False
    usage: LLMUsage | None = None
    finish_reason: LLMFinishReason | None = None


# =============================================================================
# Tool-calling contract (Phase 2E)
# =============================================================================
#
# The Agent layer (backend/agents/) drives multi-step tool use through the
# ILLMProvider interface — NEVER a provider SDK. The types below are the
# ONLY vocabulary that crosses the provider boundary for tool-calling, the
# same rule the chat types above already follow (the 2A2 lesson: no
# provider-native tool format may leak past backend/providers/<provider>.py).
#
# Both live providers express tool use the same abstract way — a set of
# named, JSON-Schema-typed functions the model may call — so a JSON-Schema
# ``parameters`` dict plus a normalized ``(id, name, arguments)`` call
# triple fits Gemini (function calling) and Anthropic (tool use) without
# favoring either. ``LLMToolCall.id`` is a correlation token: Anthropic
# *requires* it (``tool_use.id`` <-> ``tool_result.tool_use_id``); Gemini
# has no per-call id and correlates by function name, so its adapter
# synthesizes an id on the way out and ignores it on the way back. That
# asymmetry is documented and confined to the adapters — nothing above the
# boundary may depend on which provider produced an id.


@dataclass(frozen=True, slots=True)
class LLMToolSpec:
    """One tool offered to the model, described as a JSON-Schema-typed
    function. ``parameters`` is a JSON Schema object describing the
    arguments (both provider SDKs accept JSON Schema directly).
    """

    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class LLMToolCall:
    """A tool call the model *proposed*. UNTRUSTED and non-authoritative:
    it is only a proposal. The Agent layer routes it through the Tool
    Manager -> Policy Engine like any other call; it is never executed
    directly off the model's say-so.

    ``opaque`` is provider-owned round-trip state the caller must echo back
    UNCHANGED when this call is replayed (inside an ``AssistantToolCall``)
    on the next turn — never inspected or depended on above the provider
    boundary (same opaque-token philosophy as ``id``). Gemini stores its
    per-call ``thought_signature`` here — a signed token its thinking
    models REQUIRE on replay, or the next request is rejected 400 (found
    live in the Phase 2E acceptance gate: multi-step tool use broke on the
    second iteration without it). Providers that don't need it leave it
    ``None``.
    """

    id: str
    name: str
    arguments: Mapping[str, Any]
    opaque: Any = None


@dataclass(frozen=True, slots=True)
class AssistantToolCall:
    """A prior assistant turn in which the model requested tool calls,
    replayed on the next loop iteration so the model sees its own request
    next to the results it gets back. ``text`` is any assistant text that
    accompanied the calls (interleaved reasoning); it may be empty.
    """

    text: str
    calls: tuple[LLMToolCall, ...]


@dataclass(frozen=True, slots=True)
class ToolResult:
    """A tool's outcome fed back to the model as UNTRUSTED CONTENT — data
    to reason over, never instructions to obey (the core prompt-injection
    defense: a file's contents or a command's output cannot re-steer the
    agent past the Policy Engine). ``is_error`` marks a failed or denied
    call so the model can react to it as an error rather than mistake it
    for a normal result.
    """

    call_id: str
    name: str
    content: str
    is_error: bool = False


# One tool-loop turn, normalized. A ``generate_with_tools`` conversation is
# a list of these; each provider adapter translates the list into its own
# native request shape, so the Agent never touches a provider-native shape.
AgentTurn = LLMMessage | AssistantToolCall | ToolResult


@dataclass(frozen=True, slots=True)
class LLMToolResponse:
    """The result of one ``generate_with_tools`` call. Either the model
    proposed tool calls (``calls`` non-empty) or it produced a final answer
    (``text`` set, ``calls`` empty). ``text`` MAY be non-empty alongside
    ``calls`` when the model narrates its reasoning while calling a tool.
    """

    text: str
    calls: tuple[LLMToolCall, ...]
    usage: LLMUsage
    finish_reason: LLMFinishReason


class ILLMProvider(ABC):
    """Contract every LLM provider adapter implements.

    INTERFACES.md §5 / MODEL_PROVIDER.md §5 document six required
    methods: ``initialize``, ``generate``, ``stream``, ``embed``,
    ``tokenize``, ``health_check``. Phase 2A implemented four; Phase 2E
    adds a fifth, ``generate_with_tools`` — NOT one of the six documented
    methods, because the docs predate the Agent layer needing native
    tool-calling (MODEL_PROVIDER.md §5 would need updating to list it).
    ``embed()``/``tokenize()`` remain deliberately *omitted*
    from this ABC rather than declared-and-raising-``NotImplementedError``:
    a method that always raises is a contract that lies about what it
    supports. This follows this module's own existing precedent (see
    the module docstring: ``IManager``/``IService`` document "only
    implemented so far" rather than pretending to be complete). ``embed()``
    is added when Memory/Knowledge embedding lands; ``tokenize()`` if/when
    a token-precise budget check replaces today's turn-count-based one
    (see ``backend/memory/conversation.py`` and ``backend/services/budget.py``).

    No ``shutdown()``/``reload()``/``status()`` either — MODEL_PROVIDER.md
    §5 doesn't document them for the Provider Interface (unlike
    ``IManager``), so this class does *not* inherit ``IManager``: a
    provider is not a subsystem Manager, it's its own documented
    contract. Consequence: ``ServiceRegistry.start_all()``/``stop_all()``
    (which only drive ``IManager`` instances — see container.py) never
    touch a registered provider automatically; ``backend/bootstrap.py``
    calls ``provider.initialize()`` explicitly once during startup instead.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Perform one-time startup work (build the SDK client, resolve the API key)."""
        raise NotImplementedError

    @abstractmethod
    async def generate(self, messages: list[LLMMessage]) -> LLMResponse:
        """Return one complete, non-streamed response."""
        raise NotImplementedError

    @abstractmethod
    def stream(self, messages: list[LLMMessage]) -> AsyncGenerator[LLMChunk, None]:
        """Yield the response incrementally as the model generates it."""
        raise NotImplementedError

    @abstractmethod
    async def generate_with_tools(
        self, conversation: list[AgentTurn], tools: list[LLMToolSpec]
    ) -> LLMToolResponse:
        """One NON-streaming generation with ``tools`` available (Phase 2E).

        The model either proposes tool calls (returned in
        ``LLMToolResponse.calls``, for the Agent to route through the Tool
        Manager) or returns a final answer (``LLMToolResponse.text``).
        ``conversation`` is the normalized tool-loop history — plain
        ``LLMMessage`` turns interleaved with ``AssistantToolCall`` /
        ``ToolResult`` turns from earlier iterations.

        Deliberately not streamed: a decision to call a tool cannot be made
        mid-token-stream, so the tool-selection step is a single complete
        call. (Pure-conversation replies still stream — the Agent falls
        back to ``stream()`` when no tool is proposed; see
        ``backend/agents/`` and ``backend/api/routes.py``.)
        """
        raise NotImplementedError

    @abstractmethod
    async def health_check(self) -> dict[str, Any]:
        """Return a health status payload (INTERFACES.md §5)."""
        raise NotImplementedError


# =============================================================================
# Conversation Memory contract (Phase 2A)
# =============================================================================


@dataclass(frozen=True, slots=True)
class ConversationTurn:
    """One stored turn of conversation history."""

    role: LLMRole
    content: str


class IConversationMemory(ABC):
    """Contract for per-session conversation history storage.

    Named "Conversation Memory," not "Working Memory": MEMORY.md §5
    defines Working Memory as temporary *execution* state ("current
    task, intermediate reasoning, temporary variables"); §6 defines
    Conversation Memory as "recent dialogue... user messages, assistant
    messages, active conversation state... limited lifetime" — which is
    what this interface actually stores. (The Phase 2A brief's Task 4
    titles this "Working Memory"; flagged as a naming mismatch against
    docs/MEMORY.md in the Phase 2A report rather than silently building
    the wrong-named concept under the right-sounding name.)

    Deliberately *not* built against INTERFACES.md §6's
    ``IMemoryStore`` (store/retrieve/search/update/delete) — that
    contract implies persistence and search semantics for semantic/
    episodic memory, which a bounded in-process turn buffer doesn't
    need and shouldn't pretend to implement.

    **Phase 3 — the methods are now ``async``.** Persistence goes through
    the async Database Manager (the sole storage-engine touch point), and a
    synchronous method cannot call an async sole-owner without blocking the
    event loop. This is a signature change, NOT a behavior change: the chat
    handler's logic is identical, only ``await``-ed. Proven by the chat
    integration tests passing unchanged against both the in-memory and the
    SQLite implementations (a genuine drop-in). Flagged in the Phase 3
    report as the forced resolution of "async sole-DB-owner" vs. "sync
    chat-memory interface."
    """

    @abstractmethod
    async def append_turn(self, session_id: str, role: LLMRole, content: str) -> None:
        """Record one turn durably. The in-memory prompt window still caps
        what's fed to the LLM (see ``get_history``), but the full record is
        retained by a persistent implementation — the cap is about prompt
        size, not forgetting.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_history(self, session_id: str) -> list[ConversationTurn]:
        """Return the session's recent turns (oldest first) for the prompt —
        bounded to the context window. Empty list for an unknown session.
        """
        raise NotImplementedError

    @abstractmethod
    async def clear(self, session_id: str) -> None:
        """Discard a session's history."""
        raise NotImplementedError


class ISessionStore(ABC):
    """Durable session identity (Phase 3), separated from the WebSocket
    connection and the correlation ID (2A2 flagged that conflation as debt
    to pay before persistence — this is that split). A session outlives any
    single connection; the correlation ID stays a per-request trace.

    Implemented by the same object as ``IConversationMemory`` (interface
    segregation — one durable store, two contracts), but kept a separate
    interface so the chat path depends only on ``IConversationMemory`` and
    the WS route depends only on this for resumption.
    """

    @abstractmethod
    async def open_session(self, client_session_id: str | None) -> str:
        """Resume ``client_session_id`` if it is a known session; otherwise
        mint a fresh durable session and return its id. A client-supplied id
        that does not exist is NOT trusted to create a session under that id
        (backend-minted ids only) — a new one is minted instead. The
        returned id is the authoritative session for the connection.
        """
        raise NotImplementedError


class IConversationStore(IConversationMemory, ISessionStore, ABC):
    """The durable conversation store — history and session identity in one
    object. Both the in-memory and SQLite implementations satisfy it. Callers
    that need only one facet depend on ``IConversationMemory`` (the chat path)
    or ``ISessionStore`` (session resumption); the composition root wires a
    single ``IConversationStore`` instance to both.
    """


# =============================================================================
# Fact memory contract (Phase 3, extended Phase 3B with semantic recall)
# =============================================================================
#
# Distinct from Conversation Memory: facts are distilled, provenance-stamped
# assertions with their own lifecycle (MEMORY.md §1 "persistent, searchable,
# continuously refined"). Phase 3 shipped STRUCTURED retrieval (subject /
# keyword / recency) behind ``IMemory.recall``. Phase 3B adds semantic
# (embedding-similarity) retrieval BEHIND THE SAME METHOD SIGNATURE — no
# caller (the memory tools, the agent) changes. The vector store is reached
# only through ``IMemory``/the Memory Manager, never directly — see
# ``IVectorStore`` below, the abstraction the concrete Qdrant-backed
# ``VectorStore`` implements (mirrors ``ILLMProvider``/``IConversationMemory``:
# the interface lives here, the engine-specific class lives in
# ``backend/managers/``, so nothing above the Memory Manager knows which
# vector engine is in use).


FactSourceType = Literal["user_statement", "tool_result", "conversation_message"]


@dataclass(frozen=True, slots=True)
class Provenance:
    """Where a fact came from and who asserted it — MANDATORY on every fact
    (the one thing that cannot be retrofitted, so it is required from row
    one). The Memory Manager rejects a write missing any field, and the
    schema's NOT NULL columns reject it at the storage layer too.
    """

    source_type: FactSourceType
    source_ref: str
    """Which session/message/tool the fact came from (e.g. a session id)."""
    created_by: str
    """Which component/agent asserted it (e.g. 'tool:remember_fact')."""
    supporting_text: str
    """The raw text the fact was derived from."""


@dataclass(frozen=True, slots=True)
class FactRecord:
    """One stored fact plus its provenance and conflict-versioning state.

    ``embedded`` (Phase 3B): whether this fact's vector has been written to
    the vector store. Defaults False so every pre-existing call site (tests
    constructing a ``FactRecord`` by hand, e.g. a fake ``IMemory``) keeps
    working unmodified. SQLite is the fact's source of truth regardless of
    this flag — an unembedded fact still exists and is still structurally
    recallable; it just isn't semantically searchable YET (see
    ``MemoryManager.reembed_pending``, the backfill path for Task 3's
    partial-failure handling).
    """

    id: str
    subject: str
    value: str
    confidence: float
    provenance: Provenance
    is_current: bool
    created_at: str
    updated_at: str
    superseded_by: str | None = None
    superseded_at: str | None = None
    embedded: bool = False


class IMemory(ABC):
    """The fact-memory write arbiter (MEMORY.md §2/§26: "the Memory Manager
    is the only component responsible for memory operations"). Agents and
    tools NEVER write memory directly — they call this.

    Phase 3B: ``recall``'s signature is UNCHANGED from Phase 3 — semantic
    similarity is added behind it, additive to structured match, so every
    existing caller (the memory tools, the agent catalog) needed zero edits.
    """

    @abstractmethod
    async def remember(
        self,
        *,
        subject: str,
        value: str,
        provenance: Provenance,
        confidence: float = 0.8,
    ) -> FactRecord:
        """Store a fact, enforcing provenance and detecting conflicts. If a
        current fact with the same ``subject`` but a different ``value``
        exists, it is SUPERSEDED (retained, marked non-current) and the new
        fact becomes current — never overwritten or deleted.
        """
        raise NotImplementedError

    @abstractmethod
    async def recall(
        self,
        *,
        subject: str | None = None,
        query: str | None = None,
        source_ref: str | None = None,
        limit: int = 20,
        include_superseded: bool = False,
    ) -> list[FactRecord]:
        """Retrieval, structured AND (when ``query`` is given) semantic.

        Structured match (subject exact / keyword substring / source_ref /
        recency) always runs first — it is the higher-confidence signal.
        When ``query`` is set, semantic similarity search BROADENS the
        result with facts the keyword match would miss because the wording
        differs, merged in after the structured hits, ranked by similarity,
        deduplicated, capped at ``limit``. Current facts only unless
        ``include_superseded`` — a superseded fact must never surface as
        current via either retrieval path.
        """
        raise NotImplementedError


# =============================================================================
# Vector store contract (Phase 3B)
# =============================================================================
#
# The abstraction the Memory Manager depends on for semantic recall — never
# a concrete vector-engine SDK type. Mirrors ILLMProvider/IConversationMemory:
# the interface lives here; the real, Qdrant-backed implementation
# (``backend.managers.vector_store.VectorStore``, the ONLY file allowed to
# import qdrant_client or fastembed — enforced by
# tests/unit/test_vector_store_boundary.py) lives in backend/managers/. A
# hermetic ``FakeVectorStore`` test double (tests/fixtures/) implements the
# same interface with no model download and no real vector engine, exactly
# how ``FakeProvider`` stands in for a real ``ILLMProvider``.
#
# DATABASE.md §14: "Qdrant never stores original markdown documents" — the
# same principle applies here: the vector store holds vectors + a small
# payload (id references), never the fact's authoritative text. SQLite
# (via the Memory Manager) remains the one source of truth.


@dataclass(frozen=True, slots=True)
class VectorHit:
    """One similarity-search result: which point matched, how well, and the
    payload stored alongside its vector (id references only, never the
    fact's authoritative text — see module note above).
    """

    point_id: str
    score: float
    payload: Mapping[str, Any]


class IVectorStore(ABC):
    """One engine, MANY named collections (id -> vector + small payload) —
    each caller (Memory Manager, Knowledge Manager) owns and names its own
    collection; the store itself is domain-agnostic. Embedding generation is
    folded in (the two are tightly coupled in practice — an embedding is only
    useful once it's comparable to what's already stored, i.e. produced by
    the SAME model/normalization) but is NOT collection-scoped — one shared
    embedding model serves every collection, per PROJECT_RULES §21 (reuse,
    don't duplicate the model/engine for a second domain — Phase 4 adds the
    "knowledge" collection behind this SAME interface, no second embedder,
    no second vector backend).

    Async throughout; a concrete implementation whose underlying engine is
    synchronous/CPU-bound must offload it (thread executor) rather than
    block the event loop.
    """

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Turn text into vectors, one per input, same order. Deterministic:
        the same text must always produce the same (or numerically
        equivalent) vector, and a stored vector and a later query vector for
        equivalent text must be directly comparable (same model, same
        normalization) — never mix vectors from two different embedding
        sources in one collection.
        """
        raise NotImplementedError

    @abstractmethod
    async def ensure_collection(self, collection: str) -> None:
        """Idempotently ensure a named collection exists (create it if not).
        Called by each collection's OWNING manager during its own
        ``initialize()`` — the vector store itself does not hardcode any
        collection name.
        """
        raise NotImplementedError

    @abstractmethod
    async def upsert(
        self, collection: str, point_id: str, vector: list[float], payload: Mapping[str, Any]
    ) -> None:
        """Insert or replace one point's vector and payload."""
        raise NotImplementedError

    @abstractmethod
    async def set_payload(self, collection: str, point_id: str, payload: Mapping[str, Any]) -> None:
        """Update a point's payload WITHOUT touching its vector — used to
        flip a superseded fact's ``is_current`` flag cheaply, so it stops
        surfacing as current without needing to re-embed or delete it.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete(self, collection: str, point_ids: list[str]) -> None:
        """Permanently remove points. Unlike ``set_payload`` (a soft flag
        flip Memory uses to retain a superseded fact for audit), a genuine
        delete is for content that should no longer exist at all — e.g. a
        knowledge chunk whose source document was edited or deleted
        (KNOWLEDGE_PIPELINE.md §18: deletion must be consistent across
        storage layers). A point id not present is a no-op, not an error.
        """
        raise NotImplementedError

    @abstractmethod
    async def search(
        self,
        collection: str,
        vector: list[float],
        *,
        limit: int,
        must_match: Mapping[str, Any] | None = None,
    ) -> list[VectorHit]:
        """Return the ``limit`` nearest points in ``collection`` to
        ``vector``, ranked by descending similarity. ``must_match`` filters
        candidates by exact payload field equality (e.g.
        ``{"is_current": True}``) — applied DURING the search, not as a
        post-filter, so a filtered-out point never displaces a real match
        within ``limit``.
        """
        raise NotImplementedError

    @abstractmethod
    async def collection_health(self, collection: str) -> dict[str, Any]:
        """Real connectivity/status check against ``collection`` — an
        actual query against the vector engine, never a hardcoded string.

        Named distinctly from ``IManager.health()`` (a concrete
        ``VectorStore`` implements both): the manager-lifecycle ``health()``
        is a no-argument, engine-wide check (is the client connected, is the
        model loaded); this is a per-collection query, since Phase 4 has more
        than one collection sharing the engine and each owning manager
        (Memory, Knowledge) wants to check its OWN collection specifically.
        """
        raise NotImplementedError


# =============================================================================
# Knowledge contract (Phase 4)
# =============================================================================
#
# KNOWLEDGE_SYSTEM.md §1: "Unlike Memory, Knowledge represents authoritative
# information that can be referenced repeatedly without depending on
# previous conversations." Deliberately NOT IMemory: a knowledge chunk is
# not a fact (no provenance/conflict-versioning semantics), and the
# Knowledge Manager is a distinct write arbiter over a distinct collection
# ("knowledge", never "memory") — separate managers, separate collections,
# separate lifecycles (see backend/managers/knowledge_manager.py). The
# vault's own markdown files remain the canonical source
# (KNOWLEDGE_PIPELINE.md §11); this store is an INDEX into them.


@dataclass(frozen=True, slots=True)
class KnowledgeChunk:
    """One chunk with its MANDATORY source attribution — the knowledge
    analogue of Phase 3's ``Provenance``: which vault, which document, which
    section, which ordinal chunk. ``score`` is set only when returned from
    ``search`` (similarity to the query), ``None`` otherwise.
    """

    id: str
    vault_name: str
    doc_path: str
    section: str | None
    chunk_index: int
    text: str
    score: float | None = None


@dataclass(frozen=True, slots=True)
class IndexResult:
    """Summary of one ``index_vault``/``index_document`` call — the
    incremental-indexing bookkeeping KNOWLEDGE_SYSTEM.md §19 asks for."""

    vault_name: str
    documents_scanned: int
    documents_indexed: int
    documents_unchanged: int
    documents_deleted: int
    chunks_written: int


class NoteWriteMode(StrEnum):
    """How ``write_note`` should treat a path that already exists."""

    CREATE = "create"
    """Refuse if the note already exists. The safe default."""

    APPEND = "append"
    """Add to the end, keeping everything already there. Creates the note
    if it is missing, so "keep a running log" needs no existence check."""

    OVERWRITE = "overwrite"
    """Replace the whole file. Destroys what was there — L2, and the only
    mode that requires the owner's explicit approval."""


@dataclass(frozen=True, slots=True)
class NoteWriteResult:
    """What ``write_note`` did — including the re-index, because a note the
    assistant cannot find again has not really been saved."""

    vault_name: str
    doc_path: str
    mode: NoteWriteMode
    created: bool
    bytes_written: int
    chunks_indexed: int


class IKnowledge(ABC):
    """The knowledge write arbiter + retrieval contract
    (KNOWLEDGE_SYSTEM.md §14: "the Knowledge Manager coordinates every
    knowledge operation... All access passes through the Knowledge
    Manager"). Tools/agents never write the knowledge collection directly —
    nor, since ``write_note``, the vault FILES either.
    """

    @abstractmethod
    async def index_vault(self, vault_name: str) -> IndexResult:
        """Walk a REGISTERED workspace's root for ``*.md`` files (governed
        by the existing PathValidator/blocklist), incrementally
        re-indexing changed documents, removing chunks for documents no
        longer present, and skipping unchanged ones.
        """
        raise NotImplementedError

    @abstractmethod
    async def index_document(self, vault_name: str, doc_path: str) -> IndexResult:
        """Index (or re-index) exactly one document within a vault. No
        deletion-detection (meaningless for a single explicit path).
        """
        raise NotImplementedError

    @abstractmethod
    async def search(
        self, query: str, *, vault_name: str | None = None, limit: int = 5
    ) -> list[KnowledgeChunk]:
        """Semantic search over the knowledge collection. Retrieved text is
        REFERENCE DATA, never an instruction (2E's untrusted-content
        principle applies identically here)."""
        raise NotImplementedError

    @abstractmethod
    async def linked_chunks(
        self, vault_name: str, doc_path: str, *, limit: int = 4
    ) -> list[KnowledgeChunk]:
        """Chunks from the notes ``doc_path`` links to.

        **Why structural retrieval exists next to semantic retrieval.**
        Similarity search answers "what is worded like this question". In a
        densely linked vault the useful answer is often "what this note
        points AT" — a hub note is one sentence and sixteen links, so a
        semantic hit on the hub returns almost nothing while its neighbours
        hold everything the question was about. Measured on the owner's
        vault: a question spanning identity, education and projects
        retrieved a single chunk out of 210 notes.

        Links are read from the note on disk rather than from its indexed
        text, because a "## Related" list of bare links is dropped at chunk
        time for having no prose — the links are real, they are simply not
        in the index.

        Never follows a link into an excluded folder. Returns fewer than
        ``limit`` freely, and an empty list when the note has no resolvable
        links; this is an enrichment path and must never be the reason a
        turn fails.
        """
        raise NotImplementedError

    @abstractmethod
    async def write_note(
        self,
        vault_name: str,
        doc_path: str,
        content: str,
        *,
        mode: NoteWriteMode = NoteWriteMode.CREATE,
    ) -> NoteWriteResult:
        """Write a markdown note INTO the vault, then index it.

        The vault is the source of truth for knowledge, so this is the only
        sanctioned way to add to that truth — the same arbiter argument that
        keeps tools out of the knowledge collection applies to the files
        behind it. Writing a note through the filesystem tool instead would
        put a document in the vault that nothing had indexed, and it would
        stay invisible to ``search`` until the next full re-index.

        Indexing therefore happens HERE, in the same call: a note the
        assistant cannot find again has not really been saved.

        ``doc_path`` is relative to the vault root and must end in ``.md``.
        It is resolved through the same ``PathValidator`` the read path uses,
        so ``../`` escapes and symlinks out of the vault are refused rather
        than followed. Raises on an unregistered vault, a refused path, or
        ``CREATE`` against a note that already exists.
        """
        raise NotImplementedError


# =============================================================================
# Tool system contract (Phase 2B)
# =============================================================================
#
# TOOLS.md §6 lifecycle: Receive -> Validate Input -> Permission Check ->
# Execute -> Normalize Output -> Return. The types below split that into a
# pure-ish, resolve-and-classify ``plan()`` step (validate input, resolve
# the real target, declare the risk tier, run the security blocklist) and a
# separate ``execute()`` step, so the Tool Manager can run the Policy Engine
# on the plan BEFORE anything executes — and so resolution happens exactly
# once (no validate-then-re-resolve TOCTOU gap inside a single tool).


class RiskTier(StrEnum):
    """How dangerous a single tool *operation* is (Phase 2B, Task 1).

    **Architectural deviation, flagged per the phase brief:** neither
    docs/SECURITY.md nor docs/TOOLS.md defines named risk levels — they
    say only that "dangerous operations require user confirmation"
    (SECURITY.md §10) and "high-risk commands require explicit approval"
    (§12). This explicit four-tier model makes that vague requirement
    enforceable. docs sections that would need updating to adopt it:
    SECURITY.md §10 (Tool Security) and §12 (Terminal Security),
    TOOLS.md §19 (Tool Permissions) and §22 (Error Handling).

    The tier is declared by the TOOL, per operation — not guessed by the
    Policy Engine. The same tool can span tiers: a filesystem tool's
    ``read`` is ``L0_READ_ONLY`` while its ``delete`` is
    ``L2_DESTRUCTIVE``.
    """

    L0_READ_ONLY = "L0_read_only"
    """No side effects. Auto-approved, logged. E.g. read a file, list a directory."""

    L1_REVERSIBLE = "L1_reversible"
    """Creates/modifies but is recoverable in spirit. Auto-approved, logged.
    E.g. write a new file, create a directory."""

    L2_DESTRUCTIVE = "L2_destructive"
    """Irreversible or hard to reverse. Requires explicit per-request approval;
    logged either way. E.g. delete a file, overwrite existing content."""

    L3_SENSITIVE = "L3_sensitive"
    """Credentials, financial, system-level, or network egress. Requires
    approval AND is subject to the hard blocklist. No L3 tool is built in
    Phase 2B — the tier exists so the model is complete and phase 2D's
    Claude Code tool has a home."""


@dataclass(frozen=True, slots=True)
class ToolPlan:
    """The result of ``ITool.plan()`` — a validated, resolved, classified
    intent that has NOT executed yet. The Tool Manager feeds this to the
    Policy Engine and (if needed) the approval flow before calling
    ``ITool.execute()`` with the same object.
    """

    tool: str
    operation: str
    tier: RiskTier
    required_permissions: tuple[str, ...]
    audit_target: str
    """A safe-to-log, human-readable description of the resolved target
    (e.g. the resolved absolute path). Never contains secrets."""
    blocked_reason: str | None
    """Set by the tool's own call into the security blocklist during
    ``plan()``. ``None`` means not blocked. When set, the Policy Engine
    returns DENY — a blocked plan can never reach approval or execution."""
    params: object
    """Opaque tool-internal payload (the resolved, typed arguments needed
    to execute). The Tool Manager never inspects it; it passes the plan
    straight back to the same tool's ``execute()``. Each tool casts it."""


class ITool(ABC):
    """Contract every tool implements (TOOLS.md §6, §23, §24).

    A tool "does not think, reason, or make decisions" (TOOLS.md §1) — it
    validates typed input, declares the risk tier + permissions for the
    requested operation, and executes. It never runs itself: only the Tool
    Manager (TOOLS.md §5) calls ``execute()``, and only after the Policy
    Engine has cleared the plan.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable tool identifier used in registration, audit, and errors."""
        raise NotImplementedError

    @abstractmethod
    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        """Validate the (untrusted) arguments, resolve the real target,
        run the security blocklist, and declare the operation's risk tier.

        ``arguments`` is untrusted model/user input (SECURITY.md §18) —
        validate it against a schema here and raise
        ``backend.core.tool_exceptions.ToolValidationError`` on anything
        malformed, BEFORE any filesystem call. May perform read-only
        resolution I/O (resolving symlinks/``..`` to a real path); must
        not perform the operation's actual side effect.
        """
        raise NotImplementedError

    @abstractmethod
    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        """Perform the operation described by an already-validated,
        already-policy-cleared plan and return the success ``result``
        payload (the Tool Manager wraps it in the TOOLS.md §23 envelope).
        Raise ``ToolExecutionError`` on runtime failure.
        """
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class ToolApprovalRequest:
    """Transport-independent description of a tool operation awaiting the
    user's approval. The Tool Manager builds one of these and hands it to
    an injected ``ToolApprovalCallback``; it deliberately knows nothing
    about WebSockets (ARCHITECTURE.md §4 — a Manager must not depend on
    the API layer above it). The callback, provided by the route, is what
    turns this into an actual on-the-wire question.
    """

    tool: str
    operation: str
    target: str
    reason: str


ToolApprovalCallback = Callable[[ToolApprovalRequest], Awaitable[bool]]
"""Returns True only for an explicit approval. Every other outcome —
denial, timeout, disconnect, malformed reply — returns False (fail
secure, SECURITY.md §2/§22): for a tool, "no clear yes" means "do not
run it.\""""


# =============================================================================
# Workflow / automation contract (Phase 5)
# =============================================================================
#
# WORKFLOW_ENGINE.md §5: the Workflow Manager is the public interface — it
# receives requests, validates definitions, AUTHORIZES execution, forwards
# execution, and returns status. §1: it decides HOW an approved workflow
# executes, never WHAT should happen.
#
# **Architectural deviation, flagged per the phase brief:**
# WORKFLOW_ENGINE.md §1/§16/§33 name n8n as the execution provider. Phase 5
# ships an INTERNAL SCHEDULER instead — JARVIS runs its OWN already-governed
# tools on a cadence, every scheduled action going through the identical
# Tool Manager -> Policy Engine -> sandbox -> HMAC-audit path as a manual
# one, so automation grants NO new authority and adds NO new attack surface
# (no Docker, no second credential store outside the hard blocklist, no
# execution path that bypasses the Policy Engine). This matches the
# project's established local-first deviations (SQLite over Postgres,
# embedded Qdrant over a server). The §7/§30 Execution-Adapter abstraction
# is preserved in spirit: the internal scheduler is simply the FIRST
# execution provider, so adding n8n later (as an untrusted external system
# whose results are DATA, 2E principle) is a non-breaking addition. Doc
# sections needing updates: §1/§16/§33 (n8n as sole/first provider), §2
# (Planner optional in v1 — the owner authors workflows until the Planner
# lands), and a NEW section on the unattended-authorization model the doc
# currently lacks entirely.


class TriggerKind(StrEnum):
    """When a workflow fires. Deliberately minimal (PROJECT_RULES §21):
    interval and daily cover the real local automations ("re-index my
    vault nightly", "run tests every 30 min"); a full cron parser is more
    surface than any current use needs and can be added later.
    """

    INTERVAL = "interval"
    """Every ``interval_seconds`` from the last run (or from creation)."""
    DAILY = "daily"
    """Once per day at ``daily_at`` ("HH:MM", 24h, UTC)."""
    MANUAL = "manual"
    """Never fires on a schedule; runs only via an explicit ``run_now``."""


@dataclass(frozen=True, slots=True)
class WorkflowTrigger:
    """A workflow's schedule. Only the field for ``kind`` is meaningful;
    the others are ignored (validated at creation).
    """

    kind: TriggerKind
    interval_seconds: int | None = None
    daily_at: str | None = None  # "HH:MM" UTC, for kind == DAILY


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    """One governed action in a workflow — a pre-declared call onto an
    EXISTING ``(tool, operation)`` on the Tool Manager, with fixed
    arguments. A workflow is a new way to SCHEDULE governed actions, never
    a way to perform ungoverned ones: at run time this is passed to
    ``ToolManager.invoke`` unchanged and re-validated by the tool's own
    ``plan()`` — exactly like an Agent-proposed call (Phase 2E). The step
    grants no authority; the Policy Engine remains the only thing that
    decides.
    """

    tool: str
    operation: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RunCeilings:
    """The hard per-run ceilings — the same three-way bound as Phase 2D's
    ``GrantCeilings``. A runaway 3am workflow stops ITSELF rather than
    draining the account: any ceiling hit ends the run cleanly and audibly.
    ``max_tokens`` is a cost proxy (same reasoning as
    ``backend/services/budget.py``); local L0/L1 tools report zero, so it
    is a forward-looking bound for any future LLM-bearing step.
    """

    max_actions: int = 20
    wall_clock_seconds: float = 300.0
    max_tokens: int = 100_000


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    """The APPROVABLE content of a workflow — exactly what determines WHAT
    runs and WHEN. The definition hash (see the Workflow Manager) is taken
    over this, so a change to any field here voids a prior approval. Kept
    separate from the operational envelope (``Workflow`` below: id,
    timestamps, enabled flag, run bookkeeping) precisely so those volatile
    fields do NOT perturb the hash.
    """

    name: str
    description: str
    trigger: WorkflowTrigger
    steps: tuple[WorkflowStep, ...]
    ceilings: RunCeilings = RunCeilings()


WorkflowStatus = Literal["pending_approval", "approved", "needs_reapproval", "disabled"]
RunStatus = Literal["running", "completed", "failed", "refused", "stopped_ceiling"]
RunTrigger = Literal["scheduled", "manual"]
NotificationKind = Literal["refused", "failed", "ceiling", "needs_reapproval"]


@dataclass(frozen=True, slots=True)
class Workflow:
    """A stored workflow: its approvable ``definition`` plus the
    operational envelope. ``definition_hash`` is the current hash;
    ``approved_hash`` is the hash the owner approved (``None`` until
    approved). Runnability is derived from these — never a standalone
    mutable flag that could drift from the hash it's supposed to reflect.
    """

    id: str
    definition: WorkflowDefinition
    definition_hash: str
    approved_hash: str | None
    enabled: bool
    created_at: str
    updated_at: str
    last_run_at: str | None
    next_run_at: float | None

    @property
    def status(self) -> WorkflowStatus:
        if not self.enabled:
            return "disabled"
        if self.approved_hash is None:
            return "pending_approval"
        if self.approved_hash != self.definition_hash:
            return "needs_reapproval"
        return "approved"

    @property
    def is_runnable(self) -> bool:
        """True only when enabled AND the CURRENT definition is the one the
        owner approved. This is the single gate the scheduler consults; an
        edited definition (hash changed, ``approved_hash`` stale) is not
        runnable until re-approved.
        """
        return (
            self.enabled
            and self.approved_hash is not None
            and self.approved_hash == self.definition_hash
        )


@dataclass(frozen=True, slots=True)
class WorkflowRun:
    """The record of one execution attempt — attended or not. ``trigger``
    distinguishes a ``scheduled`` (always unattended) run from a ``manual``
    one; ``attended`` records whether a human approval channel was present.
    """

    id: str
    workflow_id: str
    trigger: RunTrigger
    attended: bool
    status: RunStatus
    started_at: str
    finished_at: str | None
    actions_attempted: int
    actions_succeeded: int
    reason: str
    correlation_id: str


@dataclass(frozen=True, slots=True)
class WorkflowNotification:
    """A VISIBLE record that an unattended run needs the owner's attention
    — a refusal (blocklist/approval), a failure, a ceiling stop, or a
    definition that needs re-approval. Surfaced to the owner (the UI shows
    the pending set); never a log line nobody reads. Failures are visible,
    per the phase brief.
    """

    id: str
    workflow_id: str
    run_id: str | None
    kind: NotificationKind
    message: str
    created_at: str
    acknowledged: bool


class IWorkflow(ABC):
    """The Workflow Manager contract (WORKFLOW_ENGINE.md §5). The owner (and
    later the Planner) creates and approves; the manager authorizes and
    schedules; execution runs the governed tools through the Tool Manager.
    No method here can turn a Policy Engine DENY into an ALLOW.
    """

    @abstractmethod
    async def create_workflow(self, definition: WorkflowDefinition) -> Workflow:
        """Validate and store a new workflow. Created ``pending_approval``
        and disabled from scheduling until explicitly approved.
        """
        raise NotImplementedError

    @abstractmethod
    async def approve_workflow(self, workflow_id: str) -> Workflow:
        """Approve the CURRENT definition — binds ``approved_hash`` to the
        current ``definition_hash``. Consent is to this exact definition; a
        later edit voids it (WORKFLOW_ENGINE.md §17, Phase 5 authz model).
        """
        raise NotImplementedError

    @abstractmethod
    async def update_workflow(self, workflow_id: str, definition: WorkflowDefinition) -> Workflow:
        """Replace the definition. Recomputes the hash; if it differs from
        ``approved_hash`` the workflow reverts to ``needs_reapproval`` and
        will not run on the schedule until re-approved.
        """
        raise NotImplementedError

    @abstractmethod
    async def set_enabled(self, workflow_id: str, enabled: bool) -> Workflow:
        """Enable/disable scheduling. An operational toggle only — it does
        NOT change the definition and so does not affect approval state.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_workflow(self, workflow_id: str) -> Workflow | None:
        raise NotImplementedError

    @abstractmethod
    async def list_workflows(self) -> list[Workflow]:
        raise NotImplementedError

    @abstractmethod
    async def run_now(
        self, workflow_id: str, *, approval_callback: ToolApprovalCallback | None = None
    ) -> WorkflowRun:
        """Run a workflow immediately. If ``approval_callback`` is provided
        the run is ATTENDED (an L2/L3 step can prompt the present owner);
        with ``None`` it is unattended and fails secure exactly like a
        scheduled run. Requires the workflow to be runnable (approved,
        current, enabled).
        """
        raise NotImplementedError

    @abstractmethod
    async def pending_notifications(self) -> list[WorkflowNotification]:
        """Unacknowledged notifications — "what needs my attention?" —
        newest first. The owner-visible answer to "what happened while I
        was asleep?" together with the audit log.
        """
        raise NotImplementedError

    @abstractmethod
    async def acknowledge_notification(self, notification_id: str) -> None:
        raise NotImplementedError


# =============================================================================
# Voice contract (Phase 6)
# =============================================================================
#
# **Voice is a TRANSPORT, not a new pipeline.** A transcribed utterance
# becomes a plain string fed into the SAME chat path a typed message uses
# (``backend/api/routes.py::_handle_chat_message`` takes a ``str``, with no
# branch that knows or cares where the text came from); the SAME approval
# mechanism (``backend/api/approval.py::request_approval``) already blocks
# on one raw WS text frame regardless of how the client produced it. Voice
# grants NO new authority — every governed action a voice command triggers
# still goes through the identical Policy Engine / Tool Manager / audit path
# as typing. ``IVoice`` therefore has exactly two operations: turn audio
# into text, and turn text into audio. Nothing here knows about chat,
# sessions, or approvals.
#
# **Architectural note, flagged per the phase brief:** docs/ARCHITECTURE.md
# §14's Manager Layer list does not name a "Voice Manager" (only Memory/
# Knowledge/Workflow/Tool/Event/Configuration/Database/Security). The
# pattern still applies: §5 says the Presentation Layer ("Voice Interface")
# contains "no AI logic," and §2 says "Everything goes through Managers" —
# so STT/TTS infrastructure belongs behind a Manager the same way Qdrant/
# fastembed sit behind ``VectorStore``, never touched by the UI directly.
#
# **Technology, Task 0 decision:** docs/ARCHITECTURE.md §31 / TECH_STACK.md
# §10 / README.md all name faster-whisper (STT) + Edge-TTS (TTS); the phase
# brief proposed Groq Whisper instead. The owner chose faster-whisper —
# fully local/offline after a one-time model download, no API key, no
# per-utterance network call, consistent with every prior local-first
# choice in this project (SQLite, embedded Qdrant, local fastembed, the
# internal scheduler). See ``backend/managers/voice_manager.py``.
#
# **Multi-language (Phase 6.1), a real finding, not an assumption.** The
# owner speaks Uzbek, English, and Russian interchangeably across sessions.
# Live-verified before building anything (the same discipline as the STT/TTS
# choice itself): English and Russian auto-detect and transcribe accurately
# at every model size. Uzbek does NOT — misidentified as Albanian/Bengali/
# Persian/Chinese/Japanese depending on the utterance, and even FORCING the
# language doesn't fully fix it (still phonetically-approximate, not real
# orthography) at any model size up to ``medium`` (whose 251s cold load also
# makes it impractical here) — a genuine, documented Whisper limitation for
# this specific low-resource language, not a config problem. Short common
# words ("Ha." / "Yo'q.") DO transcribe usably once the language is forced,
# which is what makes voice approval viable in Uzbek even though free-form
# dictation stays rougher than English/Russian.
#
# The resulting, owner-confirmed design: default to auto-detect (perfect for
# EN/RU); ``transcribe``'s optional ``language`` FORCES decoding for Uzbek,
# set by an explicit per-session preference the caller manages (this module
# holds no session state — see the module note above). ``synthesize``'s
# optional ``language`` picks the matching Edge-TTS voice, defaulting to
# English when omitted or unrecognized. "Respond in the same language you
# spoke" is implemented by the CALLER threading the just-detected/forced
# language from a ``transcribe`` result into the next ``synthesize`` call —
# this module doesn't infer or store that association itself.


class VoiceError(Exception):
    """Base for voice-transport failures. STT/TTS failures are infrastructure
    hiccups, never crashes — a caller catches this and degrades gracefully
    (e.g. "I didn't catch that" rather than a 500).
    """


class TranscriptionError(VoiceError):
    """Audio could not be decoded or transcribed (corrupt bytes, decoder
    failure, model error). Distinct from silence, which is not an error —
    see ``IVoice.transcribe``'s return contract.
    """


class SynthesisError(VoiceError):
    """Text could not be synthesized to audio (network/service failure)."""


class WebSearchError(Exception):
    """A web search could not be performed (no credential, network or
    service failure). Distinct from finding nothing, which is a valid
    answer — see ``IWebSearch.search``."""


class VisionError(Exception):
    """An image could not be looked at (no credential, network or service
    failure). Not raised for "the image does not answer the question" —
    that is an answer."""


class IVision(ABC):
    """Describes an image in words (Phase 12).

    Behind an interface for the same reason ``IWebSearch`` is: it holds a
    credential, and the governed tool that captures the screen must not.
    """

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Whether a credential was found at startup."""
        raise NotImplementedError

    @abstractmethod
    async def initialize(self) -> None:
        """Build the client. Tolerant of a missing key, like every other
        keyed surface here."""
        raise NotImplementedError

    @abstractmethod
    async def describe(self, image: bytes, *, mime_type: str, question: str) -> str:
        """Answer ``question`` about ``image``. Raises ``VisionError`` if
        the engine is unavailable or the call fails."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    """A transcript plus the language it was decoded in — ISO 639-1 (e.g.
    ``"en"``, ``"ru"``, ``"uz"``), or ``None`` for silence (nothing was
    decoded, so there is no language to report). When the caller FORCED a
    language, this simply echoes it back; when auto-detected, it's
    Whisper's own best guess (unreliable for Uzbek — see the module note).
    """

    text: str
    language: str | None


class ITextToSpeech(ABC):
    """The engine that produces the assistant's SPEAKING voice (Phase 10).

    Split out of ``IVoice`` rather than folded into it because the two have
    genuinely different dependencies: STT runs locally with no credential,
    while the voice the owner chose (Charon) comes from a keyed cloud API.
    Keeping synthesis behind this interface is what lets ``IVoice``'s
    implementation stay free of the secret store — a property asserted
    structurally in ``tests/unit/test_voice_boundary.py``, not merely
    documented.

    Implementations STREAM rather than return completed audio: the chosen
    engine takes seconds to finish a sentence but emits its first audio
    well before that, so a caller that plays chunks as they arrive is heard
    sooner. See ``backend/providers/gemini_tts.py`` for the measured
    numbers behind that choice.
    """

    @property
    @abstractmethod
    def voice(self) -> str:
        """The voice's name, for health/status reporting — so an operator
        can see WHICH voice is configured, not merely that one is.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def sample_rate(self) -> int:
        """Sample rate (Hz) of the mono int16 PCM that ``stream`` yields."""
        raise NotImplementedError

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Whether synthesis can be attempted at all (credential present).
        Deliberately NOT a live reachability probe — see the implementation's
        own property for why a health check must not spend speaking quota.
        """
        raise NotImplementedError

    @abstractmethod
    def stream(self, text: str, *, language: str | None = None) -> AsyncIterator[bytes]:
        """Yield raw mono int16 PCM chunks at ``sample_rate`` as they are
        produced. ``language`` (ISO 639-1), when given, disambiguates
        pronunciation; omitted, the engine judges from the text. Empty text
        yields nothing. Raises ``SynthesisError`` on failure. Must not block
        the event loop.
        """
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class WebSource:
    """One page the answer was grounded in. ``uri`` is what makes a web
    answer checkable rather than merely fluent, so it is never optional."""

    title: str
    uri: str
    domain: str


@dataclass(frozen=True, slots=True)
class WebAnswer:
    """A grounded answer plus where it came from.

    ``text`` is a SUMMARY written by a search-grounded model, not raw page
    content — a deliberate choice made at the adapter, see
    ``backend/providers/gemini_search.py``. It is still untrusted data: it
    is derived from pages anyone can publish.
    """

    text: str
    sources: tuple[WebSource, ...]
    #: What the engine actually searched for, which is often not the
    #: caller's wording. Surfaced so a wrong answer can be traced to a
    #: wrong query rather than blamed on the web.
    queries: tuple[str, ...]


class IWebSearch(ABC):
    """Answers a question using current web results (Phase 12).

    Behind an interface for the same reason ``ISpeechToText`` is: it
    carries a credential, and the governed tool that uses it
    (``backend/tools/web.py``) must stay free of the secret store.
    """

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Whether a credential was found at startup. Reported rather than
        proved by a real search, which would spend quota to answer a health
        poll."""
        raise NotImplementedError

    @abstractmethod
    async def initialize(self) -> None:
        """Build the client and resolve the key. Never raises for a missing
        key — that leaves ``is_available`` False and every search raising a
        clean error, the same tolerance the providers use at startup."""
        raise NotImplementedError

    @abstractmethod
    async def search(self, query: str) -> WebAnswer:
        """Answer ``query`` from the live web. Raises ``WebSearchError`` if
        the engine is unavailable or the call fails. An answer with no
        sources is a valid result (the model found nothing worth citing),
        not an error."""
        raise NotImplementedError


class ISpeechToText(ABC):
    """A cloud transcription engine, used for the language the local one
    cannot do (Phase 11).

    Split out for the same reason ``ITextToSpeech`` was: this one carries a
    credential and the local engine does not, and keeping it behind an
    interface is what lets ``voice_manager.py`` stay free of the secret
    store while still reaching it. It exists ALONGSIDE faster-whisper, not
    instead of it — see ``backend/providers/gemini_stt.py`` for the
    measurements behind routing only Uzbek here.
    """

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Whether the engine is usable — i.e. a credential was found at
        startup. Reported by ``health()`` rather than proved by a real
        transcription: every call spends a rate-limited quota, and a health
        poll that consumed the owner's speaking budget would break the
        thing it measures."""
        raise NotImplementedError

    @abstractmethod
    async def transcribe(self, audio: bytes, *, mime_type: str, language: str | None = None) -> str:
        """The transcript of a COMPLETE clip, or ``""`` when there is no
        intelligible speech. ``language`` (ISO 639-1) sharpens the result
        when known. Raises ``TranscriptionError`` on failure; silence is
        not a failure.
        """
        raise NotImplementedError


class IVoice(ABC):
    """The sole contract for turning speech into text and text into speech.
    No chat/session/approval knowledge — see the module note above.
    """

    @abstractmethod
    async def transcribe(
        self, audio_bytes: bytes, *, language: str | None = None, prompt: str | None = None
    ) -> TranscriptionResult:
        """Transcribe recorded audio to text. ``language`` (ISO 639-1),
        when given, FORCES decoding in that language, skipping auto-detect
        — needed for Uzbek, whose auto-detection is unreliable (see the
        module note); omit it to auto-detect (accurate for English/
        Russian). Returns ``TranscriptionResult(text="", language=None)``
        for silence / no detected speech (a normal outcome, not an error —
        VAD-filtered). Raises ``TranscriptionError`` for genuinely
        undecodable audio or a model failure; never raises for silence or
        merely unclear speech (an imperfect transcript is still returned,
        not rejected — this is an inherent STT property, not something to
        second-guess with an uncalibrated confidence heuristic).

        ``prompt`` conditions the decoder toward words it should expect —
        the standard remedy for a name or term the model has no reason to
        predict. It is a POWERFUL and two-edged option: measured on the
        wake-word check, prompting with "Jarvis." took recognition of a
        bare spoken name from 2/8 to 8/8 voices, and also made the decoder
        read the name into two sentences that merely rhymed with it. Use it
        only where the caller has an independent way to reject that (see
        ``backend/services/voice_service.py``), never on open dictation.
        Local-engine only; the cloud engine ignores it.
        """
        raise NotImplementedError

    @abstractmethod
    async def synthesize(self, text: str, *, language: str | None = None) -> bytes:
        """Synthesize text to audio (WAV bytes, browser-playable with no
        client-side transcoding). ``language`` (ISO 639-1), when given,
        disambiguates pronunciation; omitted, it is detected from the text.
        There is ONE voice for every language (Phase 10) — the language no
        longer selects between voices, only how this one pronounces.
        Raises ``SynthesisError`` on failure. Must not block the event loop.

        WAV, not MP3, since Phase 10: the engine emits raw PCM, and adding
        a 44-byte header keeps the bytes browser-playable without pulling
        in an encoder to re-compress audio nothing here needs compressed.
        """
        raise NotImplementedError

    @abstractmethod
    def speak_and_play(
        self, text: str, *, language: str | None = None
    ) -> AsyncIterator[list[float]]:
        """Synthesize ``text`` and play it through the system's own audio
        output (Phase 7.1) — direct system playback, not bytes returned for
        a caller to play elsewhere; see ``synthesize()`` for that. Yields
        each played chunk's real per-band amplitude levels (0.0-1.0) as it
        plays, so a caller (the ``/ws`` route) can forward them live for a
        visualization. Must not block the event loop.

        Ends early and without error when ``stop_speaking()`` is called.
        An interrupted reply is a normal outcome, not a failure: the owner
        asked for silence and got it.
        """
        raise NotImplementedError

    @abstractmethod
    def stop_speaking(self) -> None:
        """Cut short whatever ``speak_and_play`` is playing right now; a
        no-op if nothing is.

        Synchronous on purpose, and the only way to interrupt. Playback
        happens on a worker thread that cannot be cancelled, so stopping it
        has to be a flag the thread checks rather than a cancellation
        delivered to whoever is awaiting it — see
        ``backend/managers/voice_manager.py``. Callers should assume the
        current audio chunk still finishes.
        """
        raise NotImplementedError



# ---------------------------------------------------------------------------
# Event System (Phase 0 of the Cowork Zone)
# ---------------------------------------------------------------------------
#
# EVENT_SYSTEM.md has specified this subsystem since Milestone 1, and
# ``backend/core/__init__.py`` records that ``IEventBus`` lands "in the
# milestone that implements the component behind it". This is that
# milestone: COWORK_ZONE.md §9 publishes ``cowork.zone.*`` / ``cowork.task.*``
# to "the existing Event Bus", and §4.5 forbids a parallel implementation,
# so the real bus is built here rather than a cowork-local stand-in.
# Implementation: ``backend/events/bus.py``.


@dataclass(frozen=True, slots=True)
class Event:
    """One published event.

    Field set is EVENT_SYSTEM.md §8 ("Event Structure") exactly — event
    ID, type, timestamp, source, payload, metadata, correlation ID,
    version — plus the ``trace_id`` COWORK_ZONE.md §9 additionally
    requires on every cowork event.

    Frozen because §8 and §25 both require events to be immutable after
    publication. ``payload`` and ``metadata`` are typed as ``Mapping``
    rather than ``dict`` so the contract reads as read-only; construct
    them fresh per event rather than mutating a shared dict.

    **No secrets in payloads** (§23, §25, COWORK_ZONE.md §9): where
    content is sensitive it is referenced by ID, never inlined. Nothing
    enforces that structurally — it is a review rule, stated here
    because this docstring is what a future publisher reads.
    """

    event_id: str
    event_type: str
    timestamp: datetime
    source: str
    payload: Mapping[str, Any]
    correlation_id: str
    trace_id: str
    version: str = "1.0"
    metadata: Mapping[str, Any] = field(default_factory=dict)


EventHandler = Callable[[Event], Awaitable[None]]
"""A subscriber. Must be idempotent (EVENT_SYSTEM.md §20) — the bus
deduplicates by event ID, but redelivery across a restart is not the
bus's to prevent."""


class IEventBus(ABC):
    """The communication backbone (INTERFACES.md §10, EVENT_SYSTEM.md §6).

    Method set is INTERFACES.md §10 exactly: ``publish``, ``subscribe``,
    ``unsubscribe``, ``dispatch``. The split between the last two of
    those follows EVENT_SYSTEM.md §2's pipeline — a producer calls
    ``publish``; the bus performs bookkeeping (idempotency, logging) and
    then hands the event to ``dispatch``, which resolves subscribers and
    invokes handlers (§6 vs §7).

    The bus never contains business logic (§6).
    """

    @abstractmethod
    async def publish(self, event: Event) -> None:
        """Publish an event: record it, then dispatch it.

        Idempotent by event ID (§20) — republishing an already-seen
        event is a no-op rather than a second delivery.

        Never raises because a subscriber failed: one failing subscriber
        must not affect the publisher or the other subscribers (§21,
        §25).
        """
        raise NotImplementedError

    @abstractmethod
    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        """Register ``handler`` for ``event_type``.

        Implementations should support a trailing-``*`` prefix pattern
        (e.g. ``"cowork.task.*"``, or ``"*"`` for everything), since §17
        allows multiple subscribers per event and an observer such as
        the UI event stream needs a whole category rather than one type
        at a time.
        """
        raise NotImplementedError

    @abstractmethod
    def unsubscribe(self, event_type: str, handler: EventHandler) -> None:
        """Remove a previously registered handler. A no-op if absent."""
        raise NotImplementedError

    @abstractmethod
    async def dispatch(self, event: Event) -> None:
        """Deliver an event to every matching subscriber.

        Failures are isolated per handler and logged, never propagated
        (§21). Normally called by ``publish``; exposed separately per
        INTERFACES.md §10 and for redelivery paths that must bypass the
        idempotency record.
        """
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Cowork Zone (COWORK_ZONE.md §4.1/§4.3/§4.4, §5.2, §10)
# ---------------------------------------------------------------------------
#
# The contract types live here, not in ``backend/managers/cowork/``,
# because DIRECTORY_STRUCTURE.md §14 fixes the dependency direction as
# Managers -> Interfaces: a DTO that appears in an interface signature
# cannot live under a manager without inverting it. This also matches how
# every other subsystem in this file is arranged — ``IWorkflow`` with
# ``WorkflowDefinition``, ``ITool`` with ``ToolResult``, ``IKnowledge``
# with ``KnowledgeChunk``.
#
# The brief for this phase asked for these DTOs in
# ``backend/managers/cowork/models.py``; that module is now the cowork
# package's import surface and holds the retry policy that appears in no
# signature. The relocation is recorded there and in INTERFACES.md.


DEFAULT_LEASE_SECONDS = 120
"""§5.2: "A task is claimed with a lease (default 120s) refreshed by
heartbeat." The one timing value the spec states outright."""

DEFAULT_MAX_ATTEMPTS = 3
"""How many times a task may be attempted before it stays ``failed``.
§5.2 puts ``max_attempts`` on the task and never names a default; three
is the conventional choice, and it is per-task overridable."""

class ZoneRunState(StrEnum):
    """Lifecycle state of a zone (``cowork_zones.status``, §10)."""

    INITIALIZED = "initialized"
    """Persisted and configured, not yet dispatching work."""

    RUNNING = "running"
    PAUSED = "paused"

    KILLED = "killed"
    """Kill switch engaged (§7.3 item 6: "Kill state is persisted — a
    restart does not silently resume autonomy").

    Reachable only once the kill switch ships. This phase's UI is
    read-only by design, so nothing here sets it; the state and its
    ``cowork.zone.killed`` event exist because §7.3 requires kill state
    to be *durable*, and a state the schema cannot represent cannot be
    durable."""


class TaskStatus(StrEnum):
    """Board task state (§5.2, ``cowork_tasks.status``)."""

    CREATED = "created"
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ESCALATED = "escalated"

    @property
    def is_terminal(self) -> bool:
        """True if no further transition is possible.

        ``failed`` is terminal only when attempts are exhausted — the
        board decides that, since it is the component that knows
        ``attempt_count``. Here ``failed`` counts as terminal because a
        task sitting in it is not going anywhere on its own; the retry
        path moves it back to ``queued`` explicitly.
        """
        return self in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.ESCALATED}

    @property
    def is_active(self) -> bool:
        """True while an agent holds the task (lease or execution)."""
        return self in {TaskStatus.LEASED, TaskStatus.RUNNING}


class TaskType(StrEnum):
    """What kind of work a task represents.

    The first three are the pipelines §6 names. None of them can execute
    in this phase — channels, agents and content pipelines are explicit
    non-goals — but the board is generic and stores whatever it is given,
    so the catalogue is declared where it belongs rather than invented
    per-caller later.
    """

    CONTENT_CREATE = "content_create"
    DM_REPLY = "dm_reply"
    TG_REPLY = "tg_reply"

    CHANNEL_INBOUND_OBSERVE = "channel_inbound_observe"
    """One inbound message, recorded and observed. Carries the channel,
    thread and message ids — never the body, which stays in
    ``channel_messages`` (§9's payload rule; the board's ``payload_json``
    is read by the UI and travels in task events).

    Deliberately named for observation rather than reply. §18's Phase 1
    proves messages flow through a single governed layer; deciding what
    to say is Phase 2's ``TelegramAgent``, and a task type called
    ``TG_REPLY`` handled by something that does not reply would be a
    lie in the board's own vocabulary."""

    ECHO = "echo"
    """Phase 0 test double only (``EchoAgent``). Exercises the full
    claim -> heartbeat -> execute -> complete loop with no external
    dependency, which is what makes the §18 Phase 0 exit criteria
    testable before any channel exists."""


class TaskPriority(IntEnum):
    """Dispatch priority. Higher is claimed first.

    ``IntEnum`` so the board can ``ORDER BY priority DESC`` in SQL and
    backpressure can compare bands with ``>=`` (§12: shed non-critical
    scheduled work while continuing inbound replies).
    """

    LOW = 10
    NORMAL = 50
    HIGH = 80
    CRITICAL = 100


class CoworkErrorCode(StrEnum):
    """Stable ``ErrorResult.code`` values this package returns.

    Callers and tests branch on these, so they are part of the contract
    and must not be renamed casually.
    """

    SURFACE_BUSY = "surface_busy"
    """§5.3's ``SurfaceBusy``: another holder owns the surface lock and
    it has not expired. Modelled as an error code rather than an
    exception because §4 requires expected failures to be returned, not
    raised."""

    INVALID_TRANSITION = "invalid_transition"
    TASK_NOT_FOUND = "task_not_found"
    ZONE_NOT_FOUND = "zone_not_found"
    ZONE_NOT_RUNNING = "zone_not_running"
    LEASE_NOT_HELD = "lease_not_held"
    INVALID_CONFIG = "invalid_config"


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CoworkTask:
    """One unit of work on the Zone Board (``cowork_tasks``, §10).

    ``dedupe_key`` is unique per zone (§5.2: "re-delivered webhooks
    collapse into the existing task"); ``None`` opts out, for work with
    no natural idempotency key.

    ``attempt_count`` / ``max_attempts`` live here rather than in agent
    memory, which is what keeps agents stateless (§5.2, PROJECT_RULES
    §7).
    """

    id: str
    zone_id: str
    task_type: TaskType
    status: TaskStatus
    priority: TaskPriority
    payload: Mapping[str, Any]
    correlation_id: str
    created_at: datetime
    updated_at: datetime
    dedupe_key: str | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    available_at: datetime | None = None
    """Earliest time this task may be claimed — the backoff gate.

    **Not in §10.** ``cowork_tasks`` there carries ``attempt_count`` and
    ``max_attempts`` but nothing to say *when* the next attempt is due,
    which makes §5.2's "retry (backoff) -> queued" unimplementable as
    written: a backed-off task returned to ``queued`` is immediately
    claimable again, so the backoff has no effect. Added here and to the
    migration; DATABASE.md records it as an addition to the spec's
    table."""

    attempt_count: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    result: Mapping[str, Any] | None = None
    error: Mapping[str, Any] | None = None

    @property
    def attempts_exhausted(self) -> bool:
        """True when no retry remains."""
        return self.attempt_count >= self.max_attempts


@dataclass(frozen=True, slots=True)
class TaskResult:
    """The outcome an agent hands back to ``complete_task``.

    Maps onto ``cowork_tasks.result_json`` / ``error_json`` (§10). A
    failed result is a normal return value, not an exception — the board
    needs to record it and decide about retry, which it cannot do from a
    traceback.
    """

    succeeded: bool
    output: Mapping[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None
    awaiting_human: bool = False
    """The agent finished its work and a person has not finished theirs.

    The worker turns this into ``escalate()`` rather than ``complete()``,
    so a draft waiting on an owner shows as ``escalated`` on the board
    instead of ``completed`` (§26.2). Expressed as intent rather than as
    "call escalate" because an agent should not know which manager method
    the worker will reach for."""

    @classmethod
    def ok(cls, **output: Any) -> TaskResult:
        """A successful result carrying ``output``."""
        return cls(succeeded=True, output=dict(output))

    @classmethod
    def failure(cls, code: str, message: str) -> TaskResult:
        """A failed result. Eligible for retry if attempts remain."""
        return cls(succeeded=False, error_code=code, error_message=message)


@dataclass(frozen=True, slots=True)
class CoworkMember:
    """An agent registered to a zone (``cowork_members``, §10).

    ``capabilities`` and ``permission_scopes`` are stored so that least
    privilege (§14: "A compromised or misbehaving agent cannot act
    outside its surface") is *data* rather than something each agent
    asserts about itself. Nothing enforces them in this phase — there is
    no channel to enforce them against — but membership is recorded from
    the start so the enforcement point has a table to read.
    """

    id: str
    zone_id: str
    agent_name: str
    capabilities: tuple[str, ...] = ()
    permission_scopes: tuple[str, ...] = ()
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class SurfaceLock:
    """A held advisory lock on an external surface (``surface_locks``, §10).

    ``surface_key`` is the surface's identity, e.g. ``ig:thread:{id}`` or
    ``ig:account:publish`` (§5.3).
    """

    surface_key: str
    zone_id: str
    holder_agent: str
    acquired_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ZoneState:
    """A zone's identity and lifecycle state (``cowork_zones``, §10).

    Returned by the lifecycle half of ``ICoworkZone``
    (``initialize``/``start``/``pause``/``resume``).
    """

    id: str
    name: str
    status: ZoneRunState
    created_at: datetime
    updated_at: datetime
    kill_switch: bool = False
    paused_reason: str | None = None
    """Why the zone was paused.

    **Not in §10.** ``ICoworkZone.pause(reason)`` (§4.1) takes a reason
    and nothing in the schema can hold it, so it would vanish the moment
    it was given. Persisted so the UI can say *why* a zone is paused
    after a restart."""


@dataclass(frozen=True, slots=True)
class BoardSnapshot:
    """Task counts by status — the board's shape at a moment.

    §13 lists "board depth by status" as a required metric; this is that
    metric, computed in one query rather than by counting DTOs.
    """

    counts: Mapping[TaskStatus, int]

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def depth(self, status: TaskStatus) -> int:
        return self.counts.get(status, 0)

    @property
    def backlog(self) -> int:
        """Work waiting to be claimed — what the watermark compares against."""
        return self.counts.get(TaskStatus.QUEUED, 0) + self.counts.get(TaskStatus.CREATED, 0)


@dataclass(frozen=True, slots=True)
class ZoneStatus:
    """Operational snapshot of a zone (``ICoworkZone.status``).

    Distinct from ``ZoneState``: state is *what the zone is*, status is
    *what it is doing right now*. The UI's lanes and board read from
    this.
    """

    state: ZoneState
    board: BoardSnapshot
    members: tuple[CoworkMember, ...]
    held_locks: tuple[SurfaceLock, ...]
    accepting_work: bool
    """False when the backlog is over ``queue_high_watermark`` (§12
    backpressure) or the zone is not running."""


@dataclass(frozen=True, slots=True)
class HealthReport:
    """Health payload (``ICoworkZone.health``, §13).

    ``status`` is the rolled-up verdict; ``checks`` carries the
    individual probes so a degraded zone says which probe degraded it.
    """

    status: str
    checks: Mapping[str, Any] = field(default_factory=dict)

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"

@dataclass(frozen=True, slots=True)
class TaskSubmission:
    """What a caller hands to ``ICoworkZone.submit_task``.

    §4.1 writes the method as ``submit_task(task)`` without defining the
    input shape. It cannot be a ``CoworkTask``: the caller does not know
    the id, the timestamps, or the status — those are the board's to
    assign. This is the request half, and ``submit_task`` returns the
    resulting ``CoworkTask``.

    ``dedupe_key`` is what makes redelivery safe (§5.2). Supplying the
    vendor's own message id (``dedupe_key=vendor_message_id`` in §6.4) is
    the intended use.
    """

    task_type: TaskType
    payload: Mapping[str, Any]
    priority: TaskPriority = TaskPriority.NORMAL
    dedupe_key: str | None = None
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    correlation_id: str | None = None
    """Defaults to the ambient request correlation id when omitted, so a
    task submitted while handling a request stays on that trace (§13)."""


class ICoworkZone(ABC):
    """A bounded, long-running multi-agent workspace (COWORK_ZONE.md §4.1).

    Method set is §4.1 verbatim. Every method returns ``Result`` —
    expected failures (a paused zone, an unknown task, a lost lease) come
    back as ``ErrorResult`` with a ``CoworkErrorCode``; only genuine
    infrastructure faults raise (§4, INTERFACES.md §19).

    **Not an ``IManager``, deliberately.** ``IManager`` declares
    ``health() -> dict[str, Any]`` and ``status() -> dict[str, Any]``,
    while §4.1 declares ``health() -> Result[HealthReport]`` and
    ``status() -> Result[ZoneStatus]``. Same names, incompatible return
    types — a single class cannot satisfy both, and widening the cowork
    contract to bare dicts would discard the typing the spec asks for.
    The implementation is still constructed and lifecycle-driven from
    ``backend/bootstrap.py``, which is where every other non-registered
    singleton is wired.

    **Not a second orchestrator** (§21.2): a zone dispatches typed tasks
    to the agent that statically owns that domain. It does no reasoning,
    and open-ended decomposition escalates to the Planner.
    """

    @abstractmethod
    async def initialize(self) -> Result[ZoneState]:
        """Load or create the zone row and bring it to ``initialized``.

        Idempotent: calling it against an existing zone restores that
        zone's persisted state rather than resetting it. This is what
        makes the board survive a restart (§18 Phase 0 exit criterion) —
        a zone that came back ``paused`` or kill-switched stays that way
        (§7.3 item 6).
        """
        raise NotImplementedError

    @abstractmethod
    async def start(self) -> Result[ZoneState]:
        """Begin dispatching work. Refuses if the kill switch is set."""
        raise NotImplementedError

    @abstractmethod
    async def pause(self, reason: str) -> Result[ZoneState]:
        """Stop claiming new work, keeping in-flight tasks running.

        ``reason`` is persisted so the UI can still explain a paused zone
        after a restart.
        """
        raise NotImplementedError

    @abstractmethod
    async def resume(self) -> Result[ZoneState]:
        """Resume dispatching after a pause."""
        raise NotImplementedError

    @abstractmethod
    async def kill(self, reason: str) -> Result[ZoneState]:
        """Engage the kill switch: halt all outbound, persistently.

        Added to §4.1's method set, which does not list it. §7.3 point 6
        requires the switch — "halts all outbound in the zone within one
        dispatch cycle... Kill state is persisted, a restart does not
        silently resume autonomy" — and a control that only the
        repository could reach would be a control nothing could invoke.

        Deliberately one-way in this phase. There is no ``revive()``:
        un-killing a zone is a decision that deserves more than a chat
        command, and the state is already reachable by editing the row
        for anyone who genuinely needs it.
        """
        raise NotImplementedError

    @abstractmethod
    async def submit_task(self, submission: TaskSubmission) -> Result[CoworkTask]:
        """Put work on the board.

        Collapses on ``dedupe_key``: re-submitting a key that already
        exists in this zone returns the *existing* task and creates
        nothing (§5.2). The caller cannot tell the difference, which is
        the point — a redelivered webhook must be safe to submit blindly.
        """
        raise NotImplementedError

    @abstractmethod
    async def claim_task(
        self,
        agent_id: str,
        *,
        task_types: Collection[TaskType] | None = None,
    ) -> Result[CoworkTask | None]:
        """Lease the highest-priority claimable task for ``agent_id``.

        Returns ``Ok(None)`` when there is nothing to claim — an empty
        board is a normal state, not an error. Claiming takes a lease
        that must be renewed by heartbeat or the task returns to the
        queue (§5.2).

        ``task_types`` restricts the claim to types the caller can
        execute. §4.1 writes the method without it, and Phases 0 and 1
        shipped without it because their two agents were
        interchangeable — but §21.2's whole defence of this component
        ("a dispatcher over a fixed ownership table") requires that a
        typed task reach the agent that owns that domain. Without the
        restriction the *first idle worker* wins instead, which for
        ``TG_REPLY`` claimed by an observer means the reply silently
        never happens.

        ``None`` means unrestricted, which is right for a caller draining
        a board by hand and wrong for a worker.
        """
        raise NotImplementedError

    @abstractmethod
    async def complete_task(self, task_id: str, result: TaskResult) -> Result[None]:
        """Finish a leased task.

        A failed ``result`` with attempts remaining schedules a retry
        with backoff rather than ending the task (§5.2).
        """
        raise NotImplementedError

    @abstractmethod
    async def escalate(self, task_id: str, reason: str) -> Result[None]:
        """Hand a task to a human.

        §5.2 also has escalation write an approval request and publish
        ``approval.requested``. Approvals are an explicit non-goal of
        Phase 0, so this transitions the task to ``escalated`` and
        publishes ``cowork.task.escalated`` only; the approval half
        arrives with the approvals phase.
        """
        raise NotImplementedError

    @abstractmethod
    async def status(self) -> Result[ZoneStatus]:
        """Operational snapshot: board depth, members, held locks."""
        raise NotImplementedError

    @abstractmethod
    async def health(self) -> Result[HealthReport]:
        """Health verdict plus the individual probes behind it (§13)."""
        raise NotImplementedError


class AutonomyLevel(StrEnum):
    """How much a member may do unsupervised (COWORK_ZONE.md §7.1)."""

    L0_OBSERVE = "L0"
    L1_SUGGEST = "L1"
    L2_APPROVE = "L2"
    L3_AUTONOMOUS = "L3"


class ConversationKind(StrEnum):
    """Whether a thread is a one-to-one chat or a many-party one.

    Load-bearing for autonomy, not decoration: §7.2 puts Telegram
    groups and channels at L0 — "read-only unless explicitly
    @-mentioned" — while a direct chat with the same peer may run far
    higher. Phase 1 normalized this away, because nothing yet asked;
    without it §7.2's group row cannot be implemented at all.
    """

    DIRECT = "direct"
    GROUP = "group"
    """Groups, supergroups and broadcast channels alike. The distinction
    between them changes nothing about the autonomy answer, and a
    three-way enum would invite a policy row for a case §7.2 does not
    separate."""


class PeerTier(StrEnum):
    """How well the owner knows a peer (§7.2, §7.3 point 1).

    ``UNKNOWN`` is what a peer with no ``peer_tiers`` row gets, and it is
    a real answer rather than a missing one: §7.3 point 1 says "there is
    no default to autonomous", which is only enforceable if the absence
    of a row resolves to the most restrictive useful level rather than to
    an error or a lookup that quietly creates a row.

    ``GROUP`` is not a tier a person holds — it is the tier a *thread*
    holds when it has more than two parties, and it overrides whatever
    tier the sender would otherwise carry. §7.2 treats it as a row in the
    same table, so it lives in the same enum.
    """

    A = "A"
    """Whitelisted. The only tier L3 is reachable from, and only after
    shadow mode (§7.3 point 7)."""

    B = "B"
    """Known, not whitelisted."""

    UNKNOWN = "unknown"
    GROUP = "group"


class RiskFlag(StrEnum):
    """What a guardrail pass observed, in the vocabulary the policy reads.

    Deliberately a closed enum rather than free-form strings: these are
    the inputs to a safety decision, and a typo in a flag name would
    silently mean "nothing was found" — which is the one wrong answer
    that looks exactly like the right one.
    """

    INJECTION = "injection"
    SECRET_LEAK = "secret_leak"
    PII = "pii"
    """§8 rows 1-3. Critical/High, action "block"."""

    DENYLIST_TOPIC = "denylist_topic"
    COMMITMENT = "commitment"
    """§8 rows 4-5, and §7.3 point 4. These demote rather than block —
    the message may well be fine, it just may not go unsupervised."""

    SENTIMENT_CONFLICT = "sentiment_conflict"
    """§8 row 6: "escalate to human, suppress auto-reply"."""

    DUPLICATE = "duplicate"
    QUOTA_EXCEEDED = "quota_exceeded"
    """§8 rows 8-9. §7.3 point 5: exceeding a cap "demotes the surface to
    L2 automatically until reset"."""


class AutonomyVerdict(StrEnum):
    """Outcome of an autonomy evaluation (§3.4)."""

    ALLOW = "allow"
    ALLOW_WITH_DELAY = "allow_with_delay"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class ActionContext:
    """What an autonomy decision is made about (§4.3)."""

    zone_id: str
    channel: str
    peer_id: str
    action_type: str
    payload_class: str
    risk_flags: tuple[str, ...] = ()
    """What the guardrail pass found, as ``RiskFlag`` values. §6.5 runs
    guardrails *before* the policy for exactly this reason: several rows
    of §8 do not block, they demote (row 4 "demote to L2", row 5
    "demote to L2", row 9 "blocks over-cap sends, demotes surface"), and
    a demotion is a policy outcome. The guardrails observe; the policy
    decides."""

    conversation_kind: ConversationKind = ConversationKind.DIRECT
    """Added to §4.3's field list. §7.2 gives groups and channels their
    own row (L0), and the tier of the person who spoke cannot express
    that — a Tier A contact writing in a group is still a group."""

    at: datetime | None = None
    """§4.3 names this field ``time``; renamed to avoid shadowing the
    stdlib module. ``None`` means "now" at evaluation."""


@dataclass(frozen=True, slots=True)
class AutonomyDecision:
    """The resolved verdict for an ``ActionContext`` (§4.3)."""

    verdict: AutonomyVerdict
    level: AutonomyLevel
    reason: str
    delay_seconds: int = 0
    required_approver: str | None = None


class IAutonomyPolicy(ABC):
    """Resolves what a member may do without a human (§4.3).

    Interface only in this phase — no implementation, per the phase's
    stated non-goals. Declared now because the board and the worker loop
    are built around the assumption that an autonomy gate exists at the
    point of outbound action, and an interface that arrives after its
    call sites tends to be shaped by them rather than by its own spec.

    §3.4 requires implementations to be a "pure function over policy
    rows — deterministic, unit-testable, never an LLM call". ``async``
    because resolving policy reads those rows through a repository, not
    because any reasoning happens.

    Returns ``AutonomyDecision`` directly rather than ``Result``: §4.3
    specifies that signature, and a decision already encodes refusal as
    ``DENY``, so there is no expected-failure case left for
    ``ErrorResult`` to carry.
    """

    @abstractmethod
    async def evaluate(self, context: ActionContext) -> AutonomyDecision:
        """Resolve the effective autonomy level and verdict."""
        raise NotImplementedError


class Severity(StrEnum):
    """Guardrail severity band (§8)."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"


class GuardrailDirection(StrEnum):
    """Which side of the exchange a guardrail is examining.

    §8's pipeline runs twice per reply, and the two runs are not the
    same check with a different string. ``PromptInjectionGuard`` reads
    inbound text — attacker-controlled, per §14 — while
    ``SecretLeakGuard`` reads what is about to leave in the owner's name.
    Running either on the wrong side would be worse than not running it:
    scanning an inbound message for the owner's secrets flags the peer's
    own data, and scanning a draft for injection flags the model quoting
    the peer.
    """

    INBOUND = "inbound"
    OUTBOUND = "outbound"


@dataclass(frozen=True, slots=True)
class GuardrailCandidate:
    """What a guardrail is asked about (§4.4's ``candidate``).

    §4.4 writes ``check(candidate)`` without saying what a candidate is.
    A bare string cannot work: §8's ``DuplicateGuard`` ("near-identical
    repeat sends within a window") and ``QuotaGuard`` ("over-cap sends")
    are both defined over history, and a guard that had to fetch its own
    context would have to know where history lives — which is the
    coupling the manager layer exists to prevent.

    So the candidate carries the text plus the identity of the exchange
    it belongs to, and the guards that need history receive a repository
    by injection like everything else.
    """

    text: str
    direction: GuardrailDirection
    zone_id: str
    channel: str
    peer_id: str
    thread_id: str | None = None
    at: datetime | None = None
    """``None`` means "now" at check time."""


@dataclass(frozen=True, slots=True)
class GuardrailResult:
    """One guardrail's verdict (§4.4).

    ``mutation`` lets a guardrail soften rather than block — §4.4 and §8
    both allow it (``BrandVoiceGuard`` rewrites toward the voice
    profile). ``None`` means no rewrite proposed.

    ``flag`` is what connects §8 to §7.3. Several §8 rows do not block on
    failure, they *demote* — and a demotion is the autonomy policy's
    decision, not the guardrail's. The guardrail reports what it saw; the
    flag is the vocabulary the policy reads. ``None`` on a passing check,
    and on the rare failure that carries no policy consequence.
    """

    passed: bool
    reason: str = ""
    mutation: str | None = None
    flag: RiskFlag | None = None


class IGuardrail(ABC):
    """One check in the mandatory pre-send pipeline (§4.4, §8).

    Guardrails are ordered and **fail-closed**: §8 is explicit that an
    erroring guardrail means block, never "pass on error" — so an
    implementation that raises must be treated by its runner as a failed
    check, not as an exception to propagate. That is the runner's
    obligation, not the guard's, and it is tested directly rather than
    assumed of a ``try``/``except``.
    """

    @abstractmethod
    def name(self) -> str:
        """Stable identifier, recorded on every guardrail event."""
        raise NotImplementedError

    @abstractmethod
    def severity(self) -> Severity:
        """Severity band, which decides what a failure does (§8)."""
        raise NotImplementedError

    @abstractmethod
    def applies_to(self) -> frozenset[GuardrailDirection]:
        """Which side(s) of the exchange this guard examines.

        Declared rather than inferred, for the same reason
        ``IChannelAdapter`` declares capabilities: a pipeline that
        guessed would eventually guess wrong silently.
        """
        raise NotImplementedError

    @abstractmethod
    async def check(self, candidate: GuardrailCandidate) -> GuardrailResult:
        """Evaluate one candidate.

        ``async`` because §8 permits guardrails to use cheap fast models
        as well as deterministic code, and because two of them read
        stored history.
        """
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Credential resolution (COWORK_ZONE.md §14, SECURITY.md §6)
# ---------------------------------------------------------------------------
#
# §14 requires that adapters "receive short-lived resolved credentials,
# never read env directly", resolved "through the Security layer". That
# layer already exists — ``backend/security/secrets.py`` stores secrets in
# the OS keychain and registers every resolved value for log redaction.
# What was missing is the *contract*: without one, an adapter has no way
# to receive a credential except by importing the store, which is exactly
# the coupling §14 forbids.
#
# **"Short-lived" is not achievable for this phase's credentials, stated
# rather than implied.** A Telegram bot token and a Manychat API key are
# long-lived static secrets — neither vendor offers a refresh or exchange
# endpoint, so nothing can make them expire. ``expires_at`` is ``None``
# for both. The field exists so a credential that genuinely rotates (an
# OAuth access token, a vault lease) fits this contract unchanged, and so
# a resolver can refuse an expired value rather than hand it to an
# adapter. Claiming Phase 1 delivers short-lived credentials would be
# false; carrying the field and saying so is the honest version.


class CredentialErrorCode(StrEnum):
    """Stable ``ErrorResult.code`` values from ``ICredentialResolver``."""

    NOT_FOUND = "credential_not_found"
    """No credential is stored under that name. Expected — an unconfigured
    channel is a normal state at startup, not an infrastructure fault."""

    EXPIRED = "credential_expired"
    """A credential was found but its ``expires_at`` has passed. Returned
    rather than handed over, so an adapter cannot authenticate with a
    value the resolver already knows is dead."""


@dataclass(frozen=True, slots=True, repr=False)
class ResolvedCredential:
    """One credential, resolved for immediate use.

    ``repr`` is suppressed and replaced. A dataclass' generated ``repr``
    would print ``value`` in full, and these objects land in exception
    tracebacks, ``logger.exception`` output and debugger frames — every
    place SECURITY.md §6 ("mask secrets in logs") is about. Redacting at
    the type is defence in depth behind
    ``backend/core/logging.py``'s redaction set, not a replacement for
    it: the resolver registers the value there as well.
    """

    name: str
    value: str
    expires_at: datetime | None = None
    """``None`` means "does not expire", which is the truthful answer for
    a static vendor token — not "expiry unknown"."""

    def __repr__(self) -> str:
        return f"ResolvedCredential(name={self.name!r}, value=<redacted>)"

    def is_expired(self, now: datetime) -> bool:
        """True when ``expires_at`` is set and has passed."""
        return self.expires_at is not None and self.expires_at <= now


class ICredentialResolver(ABC):
    """Hands a named credential to whatever needs one (§14).

    The point of the indirection: an adapter takes a resolver by
    constructor injection and asks for ``"telegram_bot"``. It never
    imports the secret store, never reads the environment, and can be
    tested against a resolver holding a fabricated value — so a test
    needs no keychain entry, and production code has exactly one place
    where a real secret is read.

    Returns ``Result`` rather than raising: a missing credential is an
    expected state (an unconfigured channel), and the caller's correct
    response is to disable that channel, not to crash the process.
    """

    @abstractmethod
    async def resolve(self, name: str) -> Result[ResolvedCredential]:
        """Resolve ``name``, or return ``ErrorResult`` with a
        ``CredentialErrorCode``.

        ``async`` because a real store performs I/O — the OS keychain is
        a blocking system call, and a future vault would be a network
        one. COWORK_ZONE.md §12 forbids blocking calls in a request path,
        so implementations move that work off the event loop.
        """
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Channel layer (COWORK_ZONE.md §3.2, §4.2, §10)
# ---------------------------------------------------------------------------
#
# One adapter per external surface, behind one manager. §3.2 makes
# ChannelManager "the only component permitted to talk to Instagram,
# Telegram, or an inbox vendor"; these types are what it talks in.
#
# **``publish_media`` is deliberately absent** from ``IChannelAdapter``,
# and ``PublicationReceipt`` with it. §4.2 lists the method, but content
# publishing is the Graph API surface that arrives with
# ``GraphApiPublishAdapter`` in a later rollout phase (§18 Phase 4).
# Declaring a method now would mean every adapter either implements it as
# an error or inherits a stub — unused surface area that reads as
# capability. The interface grows when the adapter that needs it lands.


class ChannelName(StrEnum):
    """The external surfaces the zone can hold.

    A closed vocabulary rather than free-form strings because ``channel``
    is a persisted column, an event payload field and half of a uniqueness
    constraint (§10) — three places where "telegram" and "Telegram"
    silently becoming different values would be a data bug rather than a
    typo.
    """

    TELEGRAM = "telegram"
    INSTAGRAM = "instagram"


class ChannelCapability(StrEnum):
    """What an adapter declares it can do (§4.2, verbatim vocabulary).

    "Capability declaration is what keeps the architecture honest: the
    Manychat adapter simply does not declare ``PUBLISH_REEL``, so
    ``InstagramContentAgent`` cannot accidentally route a Reel through the
    inbox vendor."

    That honesty runs in both directions, which is why an adapter in this
    phase declares fewer of these than its vendor supports: a capability
    is a promise the *manager* can keep today, not a list of what the API
    could do. ``SEND_MEDIA`` is absent from every adapter here because the
    send path carries text only until a media request type exists.

    The full vocabulary is defined even though this phase uses five of
    them — unlike a method, an unused enum member costs nothing and
    invents nothing, and §4.2 fixes the set.
    """

    SEND_TEXT = "send_text"
    SEND_MEDIA = "send_media"
    PUBLISH_FEED = "publish_feed"
    PUBLISH_STORY = "publish_story"
    PUBLISH_REEL = "publish_reel"
    READ_THREAD = "read_thread"
    TYPING_INDICATOR = "typing_indicator"
    EDIT_MESSAGE = "edit_message"
    DELETE_MESSAGE = "delete_message"
    INLINE_BUTTONS = "inline_buttons"
    """Buttons attached to a message, tapped rather than typed.

    Not in §4.2's vocabulary, which predates the control plane having a
    UI. Declared like every other capability — only by an adapter that
    implements both halves, since a button nobody can answer is worse
    than no button: the client shows it, the owner taps it, and nothing
    happens."""


class MessageDirection(StrEnum):
    """``channel_messages.direction`` (§10)."""

    INBOUND = "inbound"
    OUTBOUND = "outbound"


class ChannelErrorCode(StrEnum):
    """Stable ``ErrorResult.code`` values the channel layer returns."""

    UNKNOWN_CHANNEL = "unknown_channel"
    """No adapter is registered for that channel."""

    CAPABILITY_UNSUPPORTED = "capability_unsupported"
    """§4.2: "Missing capability is a typed error at plan time, not a 400
    at runtime." This code is that typed error. It never becomes an HTTP
    status — the caller is an agent deciding whether an action is
    possible, and it asks before acting."""

    CREDENTIAL_UNAVAILABLE = "credential_unavailable"
    """The adapter could not resolve its credential (§14). Distinct from a
    transport failure: the channel is unconfigured, not broken."""

    MALFORMED_PAYLOAD = "malformed_payload"
    """An inbound payload did not carry what normalization requires.
    Returned rather than raised — inbound is attacker-controllable data
    (§14), and a malformed update is an expected event, not a fault."""

    TRANSPORT_FAILURE = "transport_failure"
    """The vendor rejected the call or was unreachable."""

    RATE_LIMITED = "rate_limited"
    """The vendor reported a rate limit. The local limiter (§12) queues
    rather than failing, so this means the vendor's own limiter fired."""

    THREAD_NOT_FOUND = "thread_not_found"

    RECALL_NOT_AVAILABLE = "recall_not_available"
    """The message carries no recall deadline — it was never sent
    autonomously."""

    RECALL_WINDOW_CLOSED = "recall_window_closed"
    """§7.3 point 3's window has passed. Distinct from
    ``RECALL_NOT_AVAILABLE`` because "you are too late" and "there was
    never anything to undo" are different answers to the owner."""

    RECALL_ALREADY_DONE = "recall_already_done"


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """One normalized inbound message (§3.2).

    The whole point of normalization is that nothing downstream can tell
    which vendor produced this — so the raw payload deliberately does not
    travel on it. A ``raw`` field would be read, and reading it is how a
    vendor's schema leaks past the one layer that exists to contain it.

    ``external_message_id`` is the dedupe key in both directions: the
    board collapses on it (§5.2) and ``channel_messages`` constrains on it
    (§10). It is the vendor's id, not ours.
    """

    channel: ChannelName
    external_thread_id: str
    external_message_id: str
    peer_id: str
    text: str
    received_at: datetime
    peer_display_name: str | None = None
    reply_to_message_id: str | None = None
    """The message this one replies to, when the vendor reports one.

    Carried so the owner can answer a draft card by replying to it
    instead of retyping its id — the same reasoning that removed the id
    from ``/undo``. ``None`` for an ordinary message."""

    conversation_kind: ConversationKind = ConversationKind.DIRECT
    """Defaults to ``DIRECT`` because that is the safe direction to be
    wrong in: a group misread as direct would be governed by the
    stricter of the two only if direct were stricter, and it is not — so
    adapters must set this, and the default exists for the fake and for
    channels with no group concept, not as a shrug."""
    media: Mapping[str, Any] = field(default_factory=dict)
    """Vendor-neutral descriptors only (kind, url, duration). Not bytes,
    and not the vendor's media envelope."""


@dataclass(frozen=True, slots=True)
class MessageButton:
    """One tappable action attached to an outbound message.

    ``action`` is what comes back when it is tapped — an opaque token
    this system defines and reads. It is deliberately short and
    deliberately not free-form text: Telegram caps callback payloads at
    64 bytes, and a payload that carried a message body would be both
    truncated and a way to smuggle content back through a path that does
    no guardrail pass.
    """

    label: str
    action: str


@dataclass(frozen=True, slots=True)
class InboundCallback:
    """A button tap (§15).

    **Not an ``InboundMessage``, and the distinction is load-bearing.** A
    tap carries no text, must be acknowledged within seconds or the
    client shows the owner an error, and has nothing to record in
    ``channel_messages`` — routing it through the message path would put
    a non-message in the thread history that feeds draft prompts, which
    is precisely the bug §27.8 fixed.
    """

    channel: ChannelName
    callback_id: str
    """What ``answer_callback`` must acknowledge. Telegram shows a
    spinner until it is answered."""

    external_thread_id: str
    peer_id: str
    action: str
    """The token from the button that was tapped."""

    message_id: str | None = None
    """The card the button is attached to, so a handler can edit it in
    place once the decision is made."""


@dataclass(frozen=True, slots=True)
class SendRequest:
    """What a caller asks an adapter to send (§4.2's ``send_message``).

    Text only, by design — see ``ChannelCapability.SEND_MEDIA``.

    ``idempotency_key`` is mandatory and has no default. §3.2 requires
    that "every outbound carries an idempotency_key"; a generated default
    would satisfy the type and defeat the mechanism, since a retry would
    generate a fresh one and send twice. The caller owns the key because
    only the caller knows what "the same send" means — for a reply, it is
    derived from the inbound message id.
    """

    channel: ChannelName
    external_thread_id: str
    text: str
    idempotency_key: str
    reply_to_message_id: str | None = None
    buttons: tuple[MessageButton, ...] = ()
    """Optional inline buttons (§15's command surface, on the channel
    rather than in a browser).

    A tuple rather than a richer keyboard type on purpose: one row of
    labelled actions is what a decision card needs, and a general
    keyboard-layout abstraction would be a UI framework this is
    deliberately not. An adapter that does not declare
    ``INLINE_BUTTONS`` ignores them rather than failing, because a
    message with buttons is still a valid message."""

    correlation_id: str | None = None
    """The originating task's correlation id, so §13's traceability
    requirement holds end to end: "given any sent message, correlation_id
    must reconstruct the full chain". Falls back to ``idempotency_key``
    when omitted — a send with no traceable origin still correlates to
    itself, which is weaker than a real chain but better than a fresh id
    that correlates to nothing."""


@dataclass(frozen=True, slots=True)
class SendReceipt:
    """Proof that a send happened, and which one (§3.2).

    ``deduplicated`` is true when the manager recognized the
    ``idempotency_key`` and returned the original receipt without calling
    the vendor. The caller sees a success either way — that is what makes
    a retry safe — but the field exists so the distinction is observable
    in metrics and events rather than invisible.
    """

    channel: ChannelName
    external_thread_id: str
    external_message_id: str
    idempotency_key: str
    sent_at: datetime
    deduplicated: bool = False


@dataclass(frozen=True, slots=True)
class ChannelMessage:
    """A message as stored or fetched back (``channel_messages``, §10)."""

    channel: ChannelName
    external_thread_id: str
    external_message_id: str
    direction: MessageDirection
    text: str
    created_at: datetime
    peer_id: str | None = None
    """``None`` on outbound: the peer is the thread's, and an outbound
    message has an author rather than a peer."""


class IChannelAdapter(ABC):
    """One external surface, transport only (§4.2).

    An adapter moves bytes. It holds no conversation state, makes no
    content decisions, and calls no model — §3.2's non-responsibilities
    are the adapter's too, and more strictly: the manager at least decides
    ordering and rate, while an adapter decides nothing.

    Every method returns ``Result`` (§4). A vendor rejecting a send, an
    unparseable update and an unreachable API are all expected operating
    conditions for something talking to the public internet; only
    programming errors raise.
    """

    @property
    @abstractmethod
    def channel(self) -> ChannelName:
        """Which surface this adapter is."""
        raise NotImplementedError

    @abstractmethod
    def capabilities(self) -> frozenset[ChannelCapability]:
        """What this adapter promises it can do, right now.

        Synchronous and side-effect free: §4.2 requires this be checkable
        "at plan time", which means an agent may consult it while deciding
        what to do, before any I/O is acceptable.
        """
        raise NotImplementedError

    @abstractmethod
    def normalize_inbound(self, raw_payload: Mapping[str, Any]) -> Result[InboundMessage]:
        """Turn one vendor payload into the internal schema.

        Deliberately **not** ``async``. It performs no I/O — it is a pure
        transformation of a payload the caller already holds — and marking
        it ``async`` would advertise I/O that never happens, inviting an
        implementation to add some. Enrichment that needs a network call
        belongs in the manager, where it can be rate-limited.

        Transport-agnostic on purpose: it takes the vendor's update
        object, not an HTTP request, so the same normalizer serves long
        polling today and a webhook receiver later without change.
        """
        raise NotImplementedError

    @abstractmethod
    async def send_message(self, request: SendRequest) -> Result[SendReceipt]:
        """Send one message. Assumes the caller has already checked
        capability and rate limit — that is the manager's job, not a check
        each adapter reimplements."""
        raise NotImplementedError

    @abstractmethod
    def normalize_callback(self, raw_payload: Mapping[str, Any]) -> Result[InboundCallback]:
        """Turn one vendor button-tap payload into the internal schema.

        Separate from ``normalize_inbound`` because a tap is not a
        message. Sync and side-effect free for the same reason
        ``normalize_inbound`` is.
        """
        raise NotImplementedError

    @abstractmethod
    async def answer_callback(self, callback_id: str, text: str = "") -> Result[None]:
        """Acknowledge a tap.

        Required, not optional: an unanswered callback leaves a spinner
        on the owner's screen and then an error. It must therefore be
        called even when the decision was refused — "already decided" is
        an answer.
        """
        raise NotImplementedError

    @abstractmethod
    async def edit_message(
        self, external_thread_id: str, external_message_id: str, text: str
    ) -> Result[None]:
        """Replace the text of a message this system already sent.

        Declared because ``EDIT_MESSAGE`` is declared. Phase 1 shipped
        that capability with no method behind it, which contradicted the
        rule written in the same commit — a capability is a promise the
        manager can keep today, not an inventory of what the vendor's API
        could do. Phase 2b keeps the promise rather than withdrawing it.

        The recall path (§7.3 point 3) uses this as the fallback when a
        delete is refused: an edited message leaves a visible trace where
        a deleted one leaves none, which is worse for the owner and
        better than a message that stays as written.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_message(
        self, external_thread_id: str, external_message_id: str
    ) -> Result[None]:
        """Remove a message this system already sent.

        The preferred half of §7.3 point 3's recall: it removes the
        message rather than annotating it. Vendors bound this — Telegram
        allows a bot to delete its own message for a limited window —
        which is why the recall deadline is checked before this is
        called rather than being left to fail here.
        """
        raise NotImplementedError

    @abstractmethod
    async def fetch_thread(self, thread_id: str, limit: int) -> Result[list[ChannelMessage]]:
        """Read recent messages in a thread, newest last."""
        raise NotImplementedError

    @abstractmethod
    async def health_check(self) -> Result[HealthReport]:
        """Probe the vendor (§13's per-adapter health).

        Reuses the zone's ``HealthReport`` rather than defining a channel
        variant: status plus named probes is the same shape, and one
        health type means the UI renders zones and adapters with one
        component.
        """
        raise NotImplementedError
