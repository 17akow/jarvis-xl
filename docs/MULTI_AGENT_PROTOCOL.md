# 🤖 MULTI_AGENT_PROTOCOL.md

> **Status:** Production
> **Purpose:** Defines the communication protocol, message format, coordination rules, lifecycle, and collaboration model between all agents in the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

J.A.R.V.I.S is a Multi-Agent AI Operating System.

Instead of a single monolithic AI, the system consists of specialized agents that collaborate to accomplish complex tasks.

Examples

- Planner Agent
- Conversation Agent
- Memory Agent
- Knowledge Agent
- Vision Agent
- Voice Agent
- Automation Agent
- Tool Agent
- System Agent
- Reflection Agent

Each agent owns a single responsibility.

---

# 2. Design Principles

The protocol is based on

- Loose Coupling
- Event-Driven Communication
- Structured Messages
- Stateless Communication
- Explicit Ownership
- Failure Isolation
- Traceability

Agents collaborate without depending on each other's implementation.

---

# 3. Architecture

```
User

↓

Planner Agent

↓

Agent Manager

↓

Agent Bus

↓

Specialized Agents

↓

Results

↓

Planner

↓

Response
```

The Planner coordinates work.

Agents execute work.

---

# 4. Agent Responsibilities

Planner Agent

- Planning
- Task decomposition
- Routing

Conversation Agent

- Dialogue management
- Context updates

Memory Agent

- Memory retrieval
- Memory storage

Knowledge Agent

- Knowledge search
- Documentation retrieval

Vision Agent

- Image understanding
- OCR
- Screen analysis

Voice Agent

- STT
- TTS

Automation Agent

- Workflow execution
- n8n integration

Tool Agent

- Tool execution
- Tool validation

Reflection Agent

- Experience analysis
- Self-improvement

System Agent

- System monitoring
- Health reporting

Responsibilities never overlap.

---

# 5. Communication Model

Agents never communicate directly.

```
Agent A

↓

Agent Bus

↓

Agent Manager

↓

Agent B
```

Every request passes through the Agent Manager.

---

# 6. Message Flow

```
Request

↓

Validation

↓

Routing

↓

Execution

↓

Response

↓

Planner
```

Every message follows the same lifecycle.

---

# 7. Message Structure

Every message contains

- Message ID
- Correlation ID
- Timestamp
- Sender
- Receiver
- Message Type
- Priority
- Payload
- Metadata

Messages are immutable after dispatch.

---

# 8. Message Types

Supported types

- Request
- Response
- Event
- Broadcast
- Notification
- Error
- Heartbeat
- Cancellation

Each message belongs to exactly one type.

---

# 9. Priorities

Priority levels

```
Critical

High

Normal

Low

Background
```

Higher-priority messages are processed first.

---

# 10. Routing

The Agent Manager determines

- Destination
- Ordering
- Retries
- Timeouts
- Failures

Agents never choose routing themselves.

---

# 11. Planner Authority

The Planner Agent

- Creates execution plans
- Selects agents
- Resolves conflicts
- Merges results
- Determines completion

The Planner is the only orchestration authority.

### Second coordination mode: the Cowork Zone

`CoworkManager` (`COWORK_ZONE.md`) schedules and dispatches work, which
looks like a second orchestrator. It is not, and the distinction is
enforceable rather than rhetorical:

- The Planner **reasons** about which agent should handle an open-ended
  request. `CoworkManager` does no reasoning at all: it maps a typed task
  to the single agent that statically owns that domain, over a fixed
  ownership table. It is a dispatcher, not a planner, and it makes zero
  LLM calls.
- The Planner owns **user-originated** requests. A Cowork Zone owns
  **externally-triggered and scheduled** work — a lane the Planner never
  had.
- Zone member agents remain registered with the Agent Manager and stay
  individually Planner-invokable. A user asking for something a member
  owns still flows Planner → Agent Manager → that agent, entering the
  zone as a task rather than bypassing it.
- A zone task that turns out to need open-ended decomposition is
  escalated **to the Planner**, never decided by `CoworkManager`.

The Zone Board is shared *state*, not a message channel between agents:
§4's rule that agents never communicate directly is unaffected.
Cross-agent notification goes `CoworkManager` → Event Bus → Agent Manager
→ target agent.

---

# 12. Context Sharing

Agents receive only the context they require.

Examples

Memory Agent

- Memory query

Vision Agent

- Image

Automation Agent

- Workflow request

Least-context access minimizes token usage and improves security.

---

# 13. State Management

Agents are stateless whenever practical.

Persistent state belongs to

- Memory Manager
- Database
- Workflow Manager

Agents should not maintain long-lived internal state.

---

# 14. Parallel Execution

Independent tasks may execute simultaneously.

Example

```
Planner

↓

Memory Agent

Knowledge Agent

Vision Agent

↓

Merge Results
```

Parallel execution reduces latency.

---

# 15. Synchronization

The Planner waits only for required dependencies.

Independent results may arrive asynchronously.

Synchronization is explicit.

---

# 16. Timeout Policy

Every request includes

- Start Time
- Timeout
- Cancellation Token

Expired requests return controlled failures.

---

# 17. Retry Policy

Retries occur only for

- Network failures
- Temporary provider failures
- Timeout recovery

Business logic failures are not retried automatically.

---

# 18. Error Handling

Errors are returned as structured messages.

They include

- Error Code
- Description
- Source Agent
- Correlation ID
- Suggested Recovery

Errors never crash other agents.

---

# 19. Event Integration

Agents publish events through the Event Bus.

Examples

- MemoryStored
- WorkflowCompleted
- ToolExecuted
- KnowledgeIndexed
- ReflectionGenerated

Events are asynchronous.

---

# 20. Security

Every message is validated.

Checks include

- Sender validation
- Receiver validation
- Permission validation
- Payload validation

Unauthorized messages are rejected.

---

# 21. Observability

Every interaction records

- Correlation ID
- Duration
- Success
- Failure
- Retry Count
- Agent Name

Interactions remain traceable end-to-end.

---

# 22. Performance

The protocol is optimized for

- Low latency
- Parallel execution
- Minimal serialization
- Efficient routing
- Scalable coordination

Communication overhead should remain minimal.

---

# 23. Agent Lifecycle

```
Initialize

↓

Register

↓

Idle

↓

Receive Task

↓

Execute

↓

Return Result

↓

Idle

↓

Shutdown
```

Lifecycle management belongs to the Agent Manager.

---

# 24. Extensibility

New agents must

- Register with the Agent Manager
- Declare capabilities
- Define supported message types
- Pass compatibility validation

No core modifications are required to add a new agent.

---

# 25. Compatibility

Future protocol versions maintain

- Message compatibility
- Routing compatibility
- Planner compatibility
- Event compatibility

Breaking protocol changes require a major version increment.

---

# 26. Design Rules

Mandatory rules

- Agents never communicate directly.
- The Planner is the only orchestration authority.
- All communication passes through the Agent Manager.
- Messages are immutable.
- Every message includes a Correlation ID.
- Communication is asynchronous whenever practical.
- Agent failures remain isolated.
- Agents remain independently testable.

---

# 27. Summary

The Multi-Agent Protocol defines how every intelligent component inside the J.A.R.V.I.S AI Operating System collaborates in a secure, scalable, and maintainable manner.

By enforcing centralized routing, structured messaging, explicit responsibilities, and event-driven coordination, the protocol enables reliable cooperation between specialized agents while preserving modularity and long-term extensibility.