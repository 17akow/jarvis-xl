# 🤖 AGENTS.md

> **Status:** Production
> **Purpose:** Defines the architecture, lifecycle, responsibilities, communication rules, and implementation standards for all AI agents in the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

J.A.R.V.I.S is built on a multi-agent architecture.

Instead of relying on a single AI model to perform every task, the system delegates work to specialized agents.

Each agent is responsible for one domain only.

Agents never communicate directly with infrastructure.

Agents never communicate directly with each other.

Every interaction is coordinated by the Agent Orchestrator.

---

# 2. Design Goals

The agent system is designed to provide:

- Modular reasoning
- Domain specialization
- High scalability
- Low coupling
- Easy testing
- Independent evolution
- Safe execution
- AI provider independence

---

# 3. Agent Architecture

```
                 Planner Agent
                      │
                      ▼
             Agent Orchestrator
                      │
     ┌────────────────┼────────────────┐
     ▼                ▼                ▼
Conversation      Coding          Browser
    Agent          Agent            Agent
     ▼                ▼                ▼
Memory          Knowledge      Automation
 Agent            Agent           Agent
     ▼                ▼                ▼
Research         Vision         System
 Agent            Agent          Agent
```

Every agent performs one specialized task.

---

# 4. Agent Principles

Every agent must follow these principles.

- Single Responsibility
- Stateless execution
- Manager-only infrastructure access
- Deterministic behavior
- Structured outputs
- Observable execution
- Independent implementation

---

# 5. Base Agent

All agents inherit the same abstract behavior.

Every agent provides:

- Name
- Description
- Capabilities
- Input schema
- Output schema
- Required permissions
- Required managers

Example

```
receive()

↓

validate()

↓

load_context()

↓

execute()

↓

return_result()
```

---

# 6. Agent Lifecycle

Every execution follows the same lifecycle.

```
Task Received

↓

Input Validation

↓

Context Loading

↓

Reasoning

↓

Manager Calls

↓

Response Generation

↓

Return Result
```

Agents never skip lifecycle stages.

---

# 7. Planner Agent

The Planner Agent is the strategic brain of the system.

Responsibilities

- Understand user goals
- Break goals into tasks
- Prioritize execution
- Select agents
- Build execution plans
- Handle retries
- Merge final results

The Planner never executes tools.

The Planner never accesses infrastructure.

---

# 8. Agent Orchestrator

The Agent Orchestrator coordinates every agent.

Responsibilities

- Route tasks
- Schedule execution
- Execute agents
- Collect outputs
- Handle failures
- Retry tasks
- Merge responses

All agents communicate only with the orchestrator.

---

# 9. Conversation Agent

Purpose

Manage natural language conversations.

Responsibilities

- Understand dialogue
- Maintain conversation flow
- Generate responses
- Preserve conversational context

Uses

- Memory Manager
- Context Engine

---

# 10. Coding Agent

Purpose

Generate and analyze source code.

Responsibilities

- Write code
- Explain code
- Refactor
- Debug
- Review
- Optimize
- Generate tests
- Generate documentation

Tools

- Filesystem
- Terminal
- Git
- GitHub

The Coding Agent never edits files directly.

All file operations go through the Tool Manager.

---

# 11. Browser Agent

Purpose

Interact with websites.

Responsibilities

- Search
- Navigate
- Scrape
- Fill forms
- Download files
- Capture screenshots

Primary Tool

Playwright

Browser automation must respect security rules.

---

# 12. Research Agent

Purpose

Collect and synthesize information.

Responsibilities

- Search multiple sources
- Compare information
- Summarize findings
- Verify consistency
- Build reports

The Research Agent never stores knowledge directly.

Knowledge updates are handled by the Knowledge Manager.

---

# 13. Vision Agent

Purpose

Analyze visual information.

Responsibilities

- Image understanding
- OCR
- UI analysis
- Object detection
- Diagram interpretation
- Screenshot analysis

The Vision Agent returns structured observations rather than modifying images.

---

# 14. Memory Agent

Purpose

Manage long-term memory.

Responsibilities

- Retrieve memories
- Classify memories
- Score importance
- Store memories
- Forget obsolete information

The Memory Agent never writes directly to databases.

All persistence goes through the Memory Manager.

---

# 15. Knowledge Agent

Purpose

Retrieve knowledge from the knowledge base.

Responsibilities

- Search Obsidian
- Retrieve embeddings
- Rank results
- Build semantic context
- Return relevant documentation

Knowledge retrieval pipeline

```
User Request

↓

Knowledge Manager

↓

Obsidian

↓

Chunk Engine

↓

Qdrant

↓

Context Builder

↓

Agent
```

Obsidian is always the canonical source.

---

# 16. Automation Agent

Purpose

Execute automation tasks.

Responsibilities

- Prepare workflow requests
- Validate automation inputs
- Forward execution plans

The Automation Agent never communicates directly with n8n.

All execution passes through:

Workflow Manager

↓

Workflow Engine

↓

Execution Adapter

↓

n8n

# 17. System Agent

Purpose

The System Agent manages local operating system interactions and runtime diagnostics.

Responsibilities

- Collect system information
- Monitor CPU and memory usage
- Monitor disk utilization
- Inspect running processes
- Execute approved system operations
- Gather diagnostics
- Report runtime health

The System Agent never executes privileged operations without explicit user approval.

---

# 18. Agent Communication

Agents never communicate directly.

All communication follows the same route.

```
Planner Agent

↓

Agent Orchestrator

↓

Target Agent

↓

Manager

↓

Infrastructure

↓

Manager

↓

Agent Orchestrator

↓

Planner
```

This architecture prevents circular dependencies and simplifies debugging.

---

# 19. Agent Context

Every agent receives only the context required for its task.

Context may include

- Current conversation
- User request
- Retrieved memories
- Relevant knowledge
- Previous execution results
- Workflow state

Agents must never access the entire system context unnecessarily.

---

# 20. Agent State

Agents are designed to be stateless.

Persistent information belongs to dedicated systems.

Persistent state includes

- Memories
- Knowledge
- Settings
- Workflow history
- User preferences

Temporary execution state exists only during task execution.

---

# 21. Agent Permissions

Every agent operates under explicit permissions.

Example

Conversation Agent

- Read Memory
- Read Knowledge

Coding Agent

- Filesystem
- Terminal
- Git

Browser Agent

- Playwright
- Web Search

Knowledge Agent

- Obsidian
- Qdrant

Automation Agent

- Workflow Engine

System Agent

- Diagnostics
- Monitoring

Agents may only use permissions assigned to them.

---

# 22. Agent Decision Model

Agents make decisions only within their assigned domain.

Strategic decisions remain the responsibility of the Planner Agent.

Execution decisions remain the responsibility of Managers.

Infrastructure decisions remain the responsibility of the underlying services.

---

# 23. Agent Failure Handling

Every agent follows the same failure strategy.

```
Execution Failure

↓

Capture Error

↓

Classify Error

↓

Retry (if safe)

↓

Return Failure

↓

Planner Decision
```

Failure Categories

- Validation Error
- Tool Error
- Network Error
- Provider Error
- Timeout
- Internal Error

Agents never hide failures.

---

# 24. Agent Retry Policy

Retryable failures include

- Temporary network issues
- LLM rate limits
- Timeout
- Service unavailable

Non-retryable failures include

- Invalid input
- Permission denied
- Unsupported operation
- Validation failure

Retries use exponential backoff.

---

# 25. Agent Output Format

Every agent returns structured results.

Example

```json
{
  "status": "success",
  "agent": "CodingAgent",
  "summary": "...",
  "result": {},
  "metadata": {},
  "execution_time_ms": 842
}
```

Errors should use the same structure.

```json
{
  "status": "error",
  "agent": "BrowserAgent",
  "error": {
    "type": "Timeout",
    "message": "Navigation exceeded timeout."
  }
}
```

---

# 26. Agent Development Rules

Every new agent must follow these rules.

- One responsibility only.
- Stateless execution.
- Structured input.
- Structured output.
- No direct infrastructure access.
- No direct database access.
- No direct communication with other agents.
- All external actions go through Managers.
- All errors must be logged.
- Every agent must be testable.

---

# 27. Adding a New Agent

New agents follow the same integration process.

```
Create Agent

↓

Define Responsibilities

↓

Register Agent

↓

Register Permissions

↓

Connect Managers

↓

Add Tests

↓

Deploy
```

The Agent Orchestrator must be updated to recognize the new agent.

---

# 27b. TelegramAgent (Cowork Zone, Phase 2a)

The first agent in this system whose output leaves the machine addressed
to another person. Registered here per `COWORK_ZONE.md` §19.

**Responsibility.** Owns Telegram inbound: reads one message and the
conversation behind it, drafts one reply, and routes that draft according
to the autonomy level the policy returns — held for the owner at L1/L2,
sent immediately and held recallable at L3 (Phase 2b). Nothing else. It
does not choose its own level and does not decide whether a topic is
safe.

**Where it lives.** `backend/agents/telegram_agent.py`, beside the
existing orchestrator rather than in the `social/` subpackage §19 names —
that package is for the two Instagram agents, and Telegram would be its
only non-Instagram member.

**Permission scope** (§21, least privilege per `COWORK_ZONE.md` §14):
Telegram only. It holds no publish scope and no Instagram scope, and it
reaches the channel exclusively through `ChannelManager`.

**Statelessness** (§26, §20). It holds no conversation state between
tasks: everything it needs comes from the task payload and from
repositories, and killing it mid-task loses nothing but a lease. It runs
inside a `ZoneWorker`, which §21.4 of `COWORK_ZONE.md` already records as
a deployment-shape deviation rather than a statelessness one.

**Task ownership** (§18, and `COWORK_ZONE.md` §21.2). It declares
`handles = {TG_REPLY}`. The declaration is required and defaultless: an
agent that could decline to declare would claim every task type, which is
the bug that made this mechanism necessary.

**Model access** (§21, `MODEL_PROVIDER.md` §19). It receives an
`ILLMProvider` by constructor injection and never imports a provider SDK.
There is no AI Manager in this codebase; see `INTERFACES.md` §17e. Every
call passes the budget guard first, because an agent triggered by an
inbound message is exactly the thing that can burn a quota.

**What it never does.** No autonomy decision, no guardrail judgement, no
send at L0, no message body in a log line or an event payload, and no
reply at all to the owner's own chat — commands are intercepted before
the board (see `COWORK_ZONE.md` §6.5). It also checks the kill switch
immediately before an autonomous send, which is the layer the worker's
own checks cannot cover.

**Failure handling** (§23). A refusal completes the task rather than
failing it: the system did what it should, and a retry would call the
model again to reach the same refusal. Only a genuinely failed step (the
inbound row unreadable, the model erroring) returns a failed
`TaskResult`, which the board then retries with backoff.

---

# 28. Future Agents

The architecture supports future specialized agents.

Examples

- Finance Agent
- Calendar Agent
- Email Agent
- CRM Agent
- Database Agent
- Translation Agent
- Audio Agent
- Video Agent
- Robotics Agent
- IoT Agent

Future agents must integrate without changing the existing architecture.

---

# 29. Summary

The J.A.R.V.I.S multi-agent system is designed around specialization, orchestration, and strict architectural boundaries.

Key principles include:

- Domain-specific agents
- Centralized orchestration
- Stateless execution
- Manager-based infrastructure access
- Structured communication
- Predictable lifecycles
- Secure permission model
- Scalable architecture

By separating planning, execution, memory, knowledge, and automation into dedicated agents, the system remains maintainable, extensible, and capable of supporting increasingly complex AI workflows without introducing unnecessary coupling.