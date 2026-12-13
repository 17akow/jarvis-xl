"""Base Agent contract and structured outcome types (AGENTS.md §5, §25, §26).

An Agent turns a natural-language request into either a conversational reply
or a set of GOVERNED tool calls. It follows the AGENTS.md §6 lifecycle
(receive -> validate -> load context -> reason -> tool calls via the Manager
-> return) and obeys §26's rules: stateless execution, structured output, and
NO direct infrastructure/tool access — every external action goes through the
injected ``ToolManager``.

Critically (the Phase 2E invariant): an Agent GRANTS NO NEW AUTHORITY. It is a
new way to *propose* a ``ToolManager.invoke`` call — the identical entry point a
human ``/tool`` command uses. The Policy Engine, blocklist, approval flow, and
audit log all sit below ``invoke`` and are untouched. The Agent holds no
``ServiceRegistry``, no provider SDK, and no credential (enforced structurally
by ``tests/unit/test_agent_boundary.py``); it receives an ``ILLMProvider`` and a
``ToolManager`` — both abstractions — for the duration of one turn.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from backend.core.interfaces import (
    ConversationTurn,
    ILLMProvider,
    LLMUsage,
    ToolApprovalCallback,
)
from backend.managers.tool_manager import ToolManager
from backend.services.budget import BudgetGuard
from backend.services.context import ContextRetriever


class AgentOutcomeKind(StrEnum):
    """What the turn produced, so the transport layer knows how to deliver it."""

    CONVERSATIONAL = "conversational"
    """No tool was used. The caller should produce the reply via the normal
    streaming path (so a plain chat still streams token-by-token) — the text
    on the outcome is unused in this case."""

    ACTED = "acted"
    """One or more tools ran (governed). ``text`` is the model's final answer,
    delivered as-is (the tool-selection step is non-streaming)."""

    HALTED = "halted"
    """The turn hit the iteration ceiling and was stopped cleanly. ``text`` is
    a plain explanation to show the owner."""


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    """A record of one tool the Agent invoked through the Tool Manager — for
    surfacing to the owner live and for the turn's metadata. ``envelope`` is
    the TOOLS.md §23 result envelope exactly as the Tool Manager returned it
    (already secret-redacted by the manager).
    """

    tool: str
    operation: str
    arguments: Mapping[str, Any]
    envelope: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class AgentOutcome:
    """The structured result of one turn (AGENTS.md §25 shape, adapted)."""

    kind: AgentOutcomeKind
    text: str
    invocations: tuple[ToolInvocation, ...]
    usage: LLMUsage
    iterations: int


# Called once per completed tool invocation so the transport can surface the
# result to the owner live (the WS route wires it to a tool_result message).
# Transport-agnostic, exactly like ``ToolApprovalCallback`` — the Agent knows
# nothing about WebSockets (AGENTS.md §4 / ARCHITECTURE.md §4).
OnToolResult = Callable[[ToolInvocation], Awaitable[None]]


class BaseAgent(ABC):
    """Abstract agent. Holds only the stable, injected ``ToolManager`` (a
    Manager, not infrastructure). Per-turn handles that vary — which provider
    answers this turn (the provider-switch may pick Claude), its budget guard,
    the approval callback — are passed to ``handle`` rather than stored, which
    is what keeps the agent stateless (AGENTS.md §4/§20) and reusable across
    turns and providers.

    Shaped so the taxonomy can grow (AGENTS.md §27): more specialized agents
    subclass this and the Orchestrator routes to them. Phase 2E builds exactly
    one — ``GeneralAgent`` — rather than pre-building empty specialists.
    """

    def __init__(
        self, tool_manager: ToolManager, *, context: ContextRetriever | None = None
    ) -> None:
        self._tool_manager = tool_manager
        # Optional so every existing construction — and every test that
        # builds an agent with nothing but a tool manager — keeps working
        # and simply runs without retrieved context.
        self._context = context

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable identifier used in logs and (later) orchestrator routing."""
        raise NotImplementedError

    @property
    @abstractmethod
    def description(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def capabilities(self) -> tuple[str, ...]:
        raise NotImplementedError

    @abstractmethod
    async def handle(
        self,
        *,
        user_message: str,
        history: Sequence[ConversationTurn],
        provider: ILLMProvider,
        budget: BudgetGuard,
        approval_callback: ToolApprovalCallback,
        on_tool_result: OnToolResult | None,
        max_iterations: int,
        spoken: bool = False,
        language: str | None = None,
    ) -> AgentOutcome:
        """Run one turn's full lifecycle and return a structured outcome.

        ``spoken`` says this turn will be READ ALOUD rather than displayed,
        which changes what a good answer looks like — short enough to
        listen to, and never claiming an action it did not take through a
        tool, since a spoken claim leaves no envelope on screen to check
        it against. ``language``, when given, forces the reply's language.
        Both are additive: the default is the typed assistant, unchanged.

        May raise ``LLMProviderError`` or ``BudgetExceededError`` (from the
        provider / budget guard) — the caller handles those exactly as it does
        for the plain chat path. It never raises for a *tool* failure or
        denial: those come back as a governed error envelope and are fed to
        the model as data.
        """
        raise NotImplementedError
