# 🛣️ ROADMAP.md

> **Status:** Living Document
> **Purpose:** Defines the long-term development roadmap, milestones, priorities, and strategic direction of the J.A.R.V.I.S AI Operating System.

---

# 1. Vision

The long-term vision is to build a production-grade AI Operating System capable of

- Understanding complex requests
- Planning autonomously
- Executing tools safely
- Managing long-running workflows
- Learning from experience
- Building long-term knowledge
- Operating across multiple AI providers

The roadmap provides structured progress toward that vision.

---

# 2. Development Principles

Roadmap planning follows

- Incremental Delivery
- Stable Architecture
- Production Readiness
- Security First
- Backward Compatibility
- Continuous Improvement

Features should only be introduced after the underlying architecture is mature.

---

# 3. Current Status

> **Read this first.** The phase numbering below is the ORIGINAL plan and
> does not match the order things were actually built in. The build ran to
> its own numbering (Phase 1 through Phase 12) and is tracked in the
> README's status table and in the git history, which are the accurate
> record. This document is the direction of travel, not the changelog.
>
> Where they disagree, the README wins.

Built and running today: an always-on voice assistant (wake word, spoken
turns, conversation window, barge-in), a desktop HUD, one governed agent
over a Tool Manager with a Policy Engine and an HMAC audit chain, durable
SQLite memory with provenance, semantic recall over local embeddings, a
knowledge pipeline, and a workflow engine with scheduling.

Not built: **vision of any kind** and **web access**. Both are named in
Phase 5 and Phase 4 below and neither exists — they are the two largest
gaps between this roadmap and the running system.

The focus shifts from architecture to implementation.

---

# 4. Phase 1 — Foundation

Objectives

- Project structure
- Configuration system
- Logging
- Event Bus
- FastAPI backend
- React desktop
- Docker environment

Deliverables

- Stable project foundation
- Local development environment
- Initial CI pipeline

Status

✅ Complete

---

# 5. Phase 2 — Core AI

Objectives

- Planner Agent
- Agent Orchestrator
- AI Manager
- Provider abstraction
- Conversation Manager

Deliverables

- Multi-provider support
- Planning pipeline
- Structured conversations

Status

✅ Complete

---

# 6. Phase 3 — Memory & Knowledge

Objectives

- Semantic memory
- Reflection memory
- Experience memory
- Obsidian integration
- Qdrant indexing

Deliverables

- Long-term memory
- Knowledge retrieval
- Context optimization

Status

✅ Complete

---

# 7. Phase 4 — Workflow Automation

Objectives

- Workflow Engine
- Execution Adapter
- n8n integration
- Tool Manager
- Workflow templates

Deliverables

- Reliable automation
- Safe tool execution
- Progress monitoring

Status

🟢 Mostly complete — Workflow Manager, Tool Manager, scheduling and
notifications are running and governed. The n8n integration was never
built; nothing depends on it.

---

# 8. Phase 5 — Voice & Vision

Objectives

- Speech-to-Text
- Text-to-Speech
- Vision understanding
- Camera integration
- Screen analysis

Deliverables

- Voice conversations
- Visual reasoning
- Multimodal interaction

Status

🟠 Half done, and the half that is missing is the interesting one. Voice is
complete end to end: wake word, always-on capture, local STT, Charon TTS,
EN/RU/UZ. Vision does not exist at all — no camera, no screen capture, no
image input on any path. This is the single largest capability gap in the
project.

---

# 9. Phase 6 — Self-Improvement

Objectives

- Reflection Engine
- Experience learning
- Workflow optimization
- Pattern recognition
- Planner improvement

Deliverables

- Better planning
- Improved workflow selection
- Continuous learning

Status

🟡 Planned

---

# 10. Phase 7 — Advanced Automation

Objectives

- Scheduled workflows
- Event-triggered automation
- Human approval workflows
- Multi-step execution
- Background jobs

Deliverables

- Autonomous automation
- Long-running workflows
- Approval system

Status

🔵 Future

---

# 11. Phase 8 — Multi-Agent Collaboration

Objectives

- Specialized agents
- Shared context
- Distributed planning
- Collaborative execution

Deliverables

- Coordinated agents
- Parallel reasoning
- Shared memory

Status

🔵 Future

---

# 12. Phase 9 — Plugin Ecosystem

Objectives

- Plugin SDK
- Plugin Manager
- Plugin Marketplace
- Third-party integrations

Deliverables

- Extensible platform
- Community ecosystem

Status

🔵 Future

---

# 13. Phase 10 — Cloud Capabilities

Objectives

- Cloud synchronization
- Multi-device support
- Remote execution
- User accounts

Deliverables

- Cross-device experience
- Remote management
- Secure synchronization

Status

🔵 Future

---

# 13b. Cowork Zone

A bounded, long-running multi-agent workspace for externally-triggered
and scheduled work — the execution mode the request-scoped Planner does
not cover. Specified in full in `COWORK_ZONE.md`; rolled out in the six
phases of its §18.

| Phase | Scope | Status |
|---|---|---|
| 0 — Skeleton | `CoworkManager`, Zone Board, surface locks, events, config, read-only UI panel. Zone runs empty. | **Delivered** |
| 1 — Channel layer | `ChannelManager`, Telegram adapter, fake, rate limiting, idempotency | **Delivered** (Manychat adapter deferred to Phase 3) |
| 2a — Telegram, governed | `TelegramAgent` at L0/L1, autonomy policy, eight guardrails, peer tiers, audit chain, kill switch, control commands | **Delivered** |
| 2b — Telegram, earned autonomy | L3 send, recall window, quota demotion, digest, shadow evaluation and the promotion gate | **Delivered** |
| 3 — Instagram DM | `InstagramInboxAgent`, lead scoring, escalation, memory | Planned |
| 4 — Content | `InstagramContentAgent`: story, then post, then reel | Planned |
| 5 — Feedback loop | `SocialAnalyticsService`, performance retrieval, weekly rollup | Planned |

Ship order is deliberately risk-ascending: the first surface to go
autonomous is the one where a mistake is cheapest to undo.

Phase 0 delivered the coordination layer with **zero external
integrations** — no channel, no LLM call, no n8n — proving the board
survives a restart, leases expire and return work to the queue,
duplicates collapse, and exactly one agent wins a contended surface.

Phase 1 delivered the channel layer with **zero AI**: a real message
enters through one governed layer, becomes a board task, and a reply goes
back out, with idempotency in both directions and outbound pacing. What
to say is still nobody's job — that is Phase 2.

Phase 2 ships in two parts (`COWORK_ZONE.md` §24). 2a is everything that
can refuse: the decision matrix, the guardrail pipeline, the audit chain
and the kill switch, with drafts going to the owner and nothing reaching
a peer unattended. 2b is everything that can act.

**"2a is delivered" does not mean a peer has been promoted.** §18's exit
criterion — 7 days, ≥20 exchanges, ≥90% agreement — is a production
condition that starts the day this ships. What is delivered is the
mechanism, proven against fixtures. 2b does not change that: it builds
the evaluator that computes the number and the gate that reads it, and
running it against real peers over real days is an operational step
rather than a code deliverable.

2b also closed two mechanism gaps that would have made promotion
unreachable in practice: nothing started the shadow clock, and drafts
were generated without conversation history — so agreement would have
been measured on replies that could not have been right
(`COWORK_ZONE.md` §27.3, §27.4).

`ManychatInstagramAdapter` was **moved from Phase 1 to Phase 3**. Its
payload shapes were specified by reference to a document that does not
exist in this repository (`COWORK_ZONE.md` §23.1), and Phase 3 is where a
real Instagram Business account arrives anyway. Building it from guessed
shapes would have produced an adapter that passed its own tests and
failed against the vendor.

---

# 14. Performance Goals

Target metrics

| Metric | Target |
|----------|--------:|
| Startup Time | < 3 seconds |
| First Response | < 2 seconds |
| API Latency | < 200 ms |
| Memory Retrieval | < 100 ms |
| Workflow Scheduling | < 300 ms |

Performance should improve with each release.

---

# 15. Quality Goals

Requirements

- High test coverage
- Stable APIs
- Structured logging
- Security validation
- Documentation updates

Every milestone must satisfy quality standards before completion.

---

# 16. Release Strategy

Development progresses through

```
Planning

↓

Implementation

↓

Testing

↓

Documentation

↓

Review

↓

Release
```

Features are released only after validation.

---

# 17. Success Metrics

Project success is measured by

- Reliability
- Performance
- Stability
- User experience
- Workflow success rate
- Memory accuracy
- Knowledge retrieval quality

Metrics guide future prioritization.

---

# 18. Risks

Potential challenges

- Provider API changes
- Increasing system complexity
- Performance bottlenecks
- Context window limitations
- Infrastructure scaling

Risks should be continuously monitored.

---

# 19. Future Vision

Long-term aspirations include

- Fully autonomous planning
- Distributed execution
- Collaborative AI agents
- Natural voice interaction
- Intelligent desktop automation
- Cross-platform synchronization
- Enterprise deployment support

The roadmap remains adaptable as requirements evolve.

---

# 20. Design Rules

Mandatory rules

- Architecture precedes implementation.
- Security is never postponed.
- Documentation accompanies every major feature.
- Every completed milestone includes automated tests.
- Backward compatibility is preferred whenever practical.
- Experimental features remain isolated behind feature flags.

---

# 21. Summary

The Roadmap defines the strategic evolution of the J.A.R.V.I.S AI Operating System from a modular desktop assistant into a scalable, intelligent AI platform.

By delivering functionality through incremental, well-defined phases, the project balances innovation with stability while maintaining a strong architectural foundation for future growth.