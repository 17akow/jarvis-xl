"""Agent Orchestrator (AGENTS.md §8) — the coordinator every turn goes through.

Minimal by design (Phase 2E scope): it holds the single ``GeneralAgent`` and
runs one turn against the provider selected for it, enforcing the hard
iteration ceiling as the coordinator-level safety bound. It is the seam where a
Planner (§7) and a multi-agent roster (§18, §27) would later plug in — routing
a turn to a specialized agent instead of always the general one — without the
transport layer above it changing.

It grants no authority of its own: it passes the injected ``ToolManager``
(via the agent), the per-turn provider/budget, and the approval callback
straight through. The Policy Engine remains the only thing that decides.
"""

from __future__ import annotations

from collections.abc import Sequence

from backend.agents.base import AgentOutcome, BaseAgent, OnToolResult
from backend.agents.general import GeneralAgent
from backend.core.interfaces import (
    ConversationTurn,
    ILLMProvider,
    ToolApprovalCallback,
)
from backend.managers.tool_manager import ToolManager
from backend.services.budget import BudgetGuard
from backend.services.context import ContextRetriever

# The hard ceiling on reason/act iterations per turn. Small on purpose: the
# existing tools are single-shot (read, write, run, delegate), so a handful of
# steps is plenty, and a tight bound is a cheap runaway backstop that complements
# the budget guard. Change it here — the one place it's defined.
DEFAULT_MAX_ITERATIONS = 6


class AgentOrchestrator:
    """Routes a turn to an agent and returns its structured outcome."""

    def __init__(
        self,
        tool_manager: ToolManager,
        *,
        agent: BaseAgent | None = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        context: ContextRetriever | None = None,
    ) -> None:
        # One general agent for now. Constructed here (not in bootstrap) so the
        # composition root only wires the orchestrator; when specialists arrive,
        # this is where they register.
        #
        # ``context`` is passed through rather than held: retrieval belongs to
        # whichever agent is answering, and a future specialist gets it on the
        # same terms. Ignored when an ``agent`` is supplied ready-made — that
        # caller already chose its own wiring.
        self._agent = agent if agent is not None else GeneralAgent(tool_manager, context=context)
        self._max_iterations = max_iterations

    async def run_turn(
        self,
        *,
        user_message: str,
        history: Sequence[ConversationTurn],
        provider: ILLMProvider,
        budget: BudgetGuard,
        approval_callback: ToolApprovalCallback,
        on_tool_result: OnToolResult | None = None,
        spoken: bool = False,
        language: str | None = None,
    ) -> AgentOutcome:
        """Run one natural-language turn. May raise ``LLMProviderError`` /
        ``BudgetExceededError`` (handled by the caller like the plain chat
        path). Never raises for a tool denial — that returns as data.

        ``spoken``/``language`` say the answer will be heard rather than
        read, and in which language. They change the persona only — the
        governance the turn runs under is identical either way.
        """
        return await self._agent.handle(
            user_message=user_message,
            history=history,
            provider=provider,
            budget=budget,
            approval_callback=approval_callback,
            on_tool_result=on_tool_result,
            max_iterations=self._max_iterations,
            spoken=spoken,
            language=language,
        )
