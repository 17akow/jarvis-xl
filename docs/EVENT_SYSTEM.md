# 📡 EVENT_SYSTEM.md

> **Status:** Production
> **Purpose:** Defines the event-driven architecture used throughout the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

The Event System enables loose coupling between components by allowing them to communicate through events rather than direct dependencies.

Instead of calling each other directly, components publish and subscribe to events.

Objectives

- Loose coupling
- Scalability
- Extensibility
- Observability
- Fault isolation
- Asynchronous processing

---

# 2. Architecture

```
Event Producer

↓

Event Bus

↓

Event Dispatcher

↓

Event Subscribers

↓

Managers / Agents / Services
```

No component communicates directly through events without the Event Bus.

---

# 3. Responsibilities

The Event System is responsible for

- Event publishing
- Event routing
- Event subscription
- Event delivery
- Retry handling
- Event logging
- Event monitoring

---

# 4. Design Principles

The Event System follows

- Event-driven architecture
- Loose coupling
- Asynchronous execution
- Idempotent handlers
- Reliable delivery
- Observable execution

---

# 5. Event Lifecycle

```
Create Event

↓

Publish

↓

Queue

↓

Dispatch

↓

Handle

↓

Complete

↓

Archive
```

Every event follows the same lifecycle.

---

# 6. Event Bus

The Event Bus acts as the communication backbone.

Responsibilities

- Receive events
- Register subscribers
- Route events
- Dispatch events
- Track delivery

The Event Bus never contains business logic.

---

# 7. Event Dispatcher

The Event Dispatcher delivers events to subscribers.

Responsibilities

- Resolve subscribers
- Invoke handlers
- Retry failures
- Record execution status

---

# 8. Event Structure

Every event contains

- Event ID
- Event Type
- Timestamp
- Source
- Payload
- Metadata
- Correlation ID
- Version

Events should be immutable after publication.

---

# 9. Event Categories

Examples

System Events

Conversation Events

Memory Events

Knowledge Events

Workflow Events

Tool Events

Agent Events

UI Events

Security Events

Monitoring Events

---

# 10. Conversation Events

Examples

- ConversationStarted
- MessageReceived
- ResponseGenerated
- ConversationEnded

These events coordinate conversation processing.

---

# 11. Memory Events

Examples

- MemoryStored
- MemoryUpdated
- MemoryRetrieved
- MemoryCompressed
- MemoryDeleted

Memory components subscribe to these events.

---

# 12. Knowledge Events

Examples

- VaultUpdated
- DocumentIndexed
- ChunkCreated
- EmbeddingGenerated
- KnowledgeRefreshed

Knowledge indexing is event-driven.

---

# 13. Workflow Events

Examples

- WorkflowCreated
- WorkflowStarted
- WorkflowCompleted
- WorkflowFailed
- WorkflowCancelled

Workflow progress is published as events.

---

# 14. Tool Events

Examples

- ToolRequested
- ToolStarted
- ToolCompleted
- ToolFailed

Tool execution is observable through events.

---

# 15. Agent Events

Examples

- PlannerStarted
- AgentInvoked
- AgentCompleted
- AgentFailed

Agent execution becomes visible across the system.

---

# 15b. Cowork Zone Events

Published by the Cowork Zone (`COWORK_ZONE.md` §9). Zone, Board,
Channel and most of Governance are implemented; the Content category
belongs to a later rollout phase and is deliberately not declared yet —
an event name for a subsystem that cannot publish it documents
capability that does not exist.

**Zone**

- `cowork.zone.started`
- `cowork.zone.paused`
- `cowork.zone.killed`
- `cowork.zone.health_degraded`

**Board**

- `cowork.task.created`
- `cowork.task.claimed`
- `cowork.task.completed`
- `cowork.task.failed`
- `cowork.task.escalated`
- `cowork.task.lease_expired`

**Channel** (added by Phase 1)

- `channel.message.received`
- `channel.message.sent`
- `channel.send.failed`
- `channel.rate_limited`

**Governance** (added by Phase 2a)

- `autonomy.decision.made`
- `guardrail.violation`
- `approval.requested`
- `approval.granted`
- `approval.rejected`
- `autonomy.level.changed` (Phase 2b)
- `message.recalled` (Phase 2b)

`autonomy.level.changed` fires only on a **persisted** change: a peer
clearing shadow mode, or a tier granted by hand. A quota or denylist
demotion is transient by §7.3's own wording ("automatically until
reset"), so it is a state the next decision recomputes rather than a
change to a level — it surfaces as `autonomy.decision.made` carrying the
lowered level and its reason (`COWORK_ZONE.md` §26.3). It also fires only
on the crossing, never on every evaluation: an event that fires when
nothing changed is one an operator learns to ignore.

`message.recalled` carries §9's name, which has neither a `channel.` nor
a governance prefix. It is published by `ChannelManager`, since that is
the component that performs the withdrawal, and the UI's pattern tuple
gained `message.*` to match — the name is §9's, so the subscription bends
rather than the event.

Governance events carry ids, verdicts and guardrail names — never the
draft text. A draft is a message about to be sent in the owner's name;
the text lives in `approval_requests` and `cowork_audit` where something
entitled to read it can.

Names are defined once, as an enum, in `backend/events/types.py`: a typo
in a bare string publishes successfully and is never received, failing
silently.

Every cowork event additionally carries a **trace ID** alongside the
correlation ID (§8), per `COWORK_ZONE.md` §9. With no distributed tracer
in this system yet, the two are equal — the trace *is* the correlation
chain — and the field is in place for a real tracer to fill later.

Task events are stamped with the **task's own** correlation ID rather
than the ambient request's, so work submitted during one request and
executed minutes later by a worker still reports the trace it was created
on. This is what makes `COWORK_ZONE.md` §13's requirement — that one
`correlation_id` reconstructs the whole chain — actually hold.

Task **payloads are never published**. A task payload is arbitrary
caller-supplied data (a DM body, once channels exist); events carry task
id, zone, type, status and attempt counters instead, which is what a
timeline and a trace need. See §23.

`cowork.task.failed` is published for both a retry and a final failure,
distinguished by `will_retry` in the payload rather than by a second
event name — a timeline should show every failure, not only the last one.

**No message bodies travel on channel events either**, for a stronger
reason than the task-payload rule: inbound text is both a peer's private
message and attacker-controllable data (`SECURITY.md` §9,
`COWORK_ZONE.md` §14), and a bus fans it out to every subscriber
including a WebSocket a browser holds open. Channel events carry channel,
thread id, message id and peer id; a subscriber that needs the text reads
the row it is entitled to read.

`channel.rate_limited` is published **only when a send actually waited**
on the limiter. Firing on every send would make it mean "a message went
out", which is what `channel.message.sent` already means. Its payload
carries `waited_seconds`, so a rate-limit spike is measurable rather than
merely countable.

Channel events carry the **originating task's correlation id**, derived
deterministically from the message as `{channel}:{external_message_id}`.
Derivation rather than generation is what lets the channel layer and the
board reach the same value without threading an id between two managers
that do not know each other — and it means a redelivery correlates to the
same chain instead of starting a second one.

**Subscription patterns.** The bus matches a single trailing `*`, and
these are sibling roots rather than nested ones, so one pattern cannot
cover them. §9's Governance category is itself three roots —
`autonomy.`, `guardrail.` and `approval.` — which is a property of the
names §9 chose, not a design decision here. `ZONE_STREAM_PATTERNS` in
`backend/events/types.py` names the whole tuple the UI timeline
subscribes to, so a future category joins it in one place rather than by
finding every subscriber.

---

# 16. System Events

Examples

- Startup
- Shutdown
- ConfigurationReloaded
- HealthCheckCompleted
- BackupCreated

Infrastructure components consume these events.

---

# 17. Event Routing

```
Publisher

↓

Event Bus

↓

Dispatcher

↓

Subscribers
```

Multiple subscribers may receive the same event.

---

# 18. Event Ordering

Ordering rules

- Events from the same source maintain order.
- Independent events may execute concurrently.
- Ordering guarantees are limited to a single event stream.

---

# 19. Retry Policy

Retryable failures include

- Temporary network errors
- Timeout
- Service unavailable

Retries use exponential backoff.

Permanent failures are logged and reported.

**Implementation note.** The in-process Event Bus does not retry handler
failures. The failures listed above are transient conditions of talking
to something *outside* the process; an in-process handler that raises has
a bug, and retrying it immediately re-runs the same failure. Exponential
backoff for genuinely retryable work exists where that work lives — the
Cowork Zone's board applies it per task via `attempt_count`,
`max_attempts` and a next-attempt gate (`COWORK_ZONE.md` §5.2). Recorded
so the omission reads as a decision.

---

# 20. Idempotency

Every event handler must be idempotent.

Repeated delivery of the same event must not produce duplicate side effects.

Idempotency is enforced using the Event ID.

---

# 21. Error Handling

```
Handler Failure

↓

Retry

↓

Dead Letter Queue (Future)

↓

Alert

↓

Log
```

The failure of one subscriber must not interrupt others.

---

# 22. Event Monitoring

Metrics

- Published Events
- Processed Events
- Failed Events
- Average Processing Time
- Queue Length
- Retry Count

Monitoring data supports operational health.

---

# 23. Security

Security requirements

- Validate event payloads
- Verify event source
- Protect sensitive data
- Audit privileged events

Events must never expose secrets.

---

# 24. Future Enhancements

The Event Bus itself is now implemented (`backend/events/bus.py`) as a
single-process, in-memory bus: this application is one FastAPI process
and one desktop user. It enforces §8/§25 immutability, §20 idempotency by
event ID over a bounded window, §21/§25 per-subscriber failure isolation,
and §25 logging. Subscriptions additionally support a trailing-`*` prefix
so an observer such as the UI event stream can take a whole category
rather than registering each type by hand.

Delivery is sequential, awaited, and in registration order — §18 requires
events from one source to maintain order, and a publisher awaiting
`publish()` should know its subscribers have run. Handlers must therefore
not block the event loop.

Planned capabilities

- Distributed Event Bus
- Persistent Event Store
- Dead Letter Queue
- Event Replay
- Event Version Migration
- Cross-process Messaging
- Cloud Event Streaming

---

# 25. Design Rules

Mandatory rules

- Components communicate through the Event Bus.
- Events are immutable.
- Event handlers are idempotent.
- Every event includes metadata.
- Events must be logged.
- Sensitive data must never appear in event payloads.
- One failing subscriber must not affect others.

---

# 26. Summary

The Event System provides a scalable, loosely coupled communication layer for the J.A.R.V.I.S AI Operating System.

By routing all asynchronous communication through a centralized Event Bus, the architecture remains modular, observable, resilient, and extensible while minimizing direct dependencies between agents, managers, and infrastructure components.