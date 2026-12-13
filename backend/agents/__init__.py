"""Agent Layer — turns natural language into GOVERNED tool calls.

Phase 2E builds the MINIMAL honest version of AGENTS.md's architecture: an
``AgentOrchestrator`` (§8) over a single capable ``GeneralAgent`` (§5/§6) that
converses or proposes tool calls. The full 11-agent roster (Conversation,
Coding, Browser, Vision, Knowledge, Memory, Automation, Research, System) plus
the Planner (§7) are deferred until the managers they depend on exist — the
shape here lets that taxonomy grow without rework (§27), rather than
pre-building empty specialists.

The Agent layer grants NO NEW AUTHORITY: it is a new way to *propose* a
``ToolManager.invoke`` call — the same entry point a human ``/tool`` command
uses. Everything below it (Policy Engine, hard blocklist, approval flow, audit)
is untouched. Agents access infrastructure only through the injected
``ToolManager`` and drive tool-calling only through ``ILLMProvider`` — never a
provider SDK, a ``ServiceRegistry``, or a credential (AGENTS.md §4/§26,
enforced by ``tests/unit/test_agent_boundary.py``).
"""

from backend.agents.orchestrator import AgentOrchestrator

__all__ = ["AgentOrchestrator"]
