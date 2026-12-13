# 🧑‍🚀 COWORK_ZONE.md

> **Status:** Production Specification (Implementation Pending)
> **Version:** 1.0.0
> **Purpose:** Defines the Cowork Zone — a bounded, long-running multi-agent workspace in which domain-owning agents operate concurrently on external surfaces (Instagram, Telegram) under a single coordinator, with shared state, explicit autonomy policy, and human oversight.
> **Supersedes nothing.** Extends: `AGENTS.md`, `MULTI_AGENT_PROTOCOL.md`, `WORKFLOW_ENGINE.md`, `EVENT_SYSTEM.md`, `Agent1_Agent2_Architecture.md`.

---

# 1. Overview

## 1.1 Problem statement

The documented Agent Orchestrator (`AGENTS.md`, `MULTI_AGENT_PROTOCOL.md`) is **request-scoped**: the Planner receives a user request, decomposes it, fans out to stateless agents, merges results, and the execution ends. That model is correct for "answer this / do this now" work.

Instagram and Telegram operation is a different shape of work:

- It is **triggered externally** (an inbound DM, a webhook) or **by schedule** (daily content run), not by a user request.
- It is **long-running and stateful across days** (a lead conversation, a content calendar).
- It **owns an external surface** — two agents writing to the same Instagram thread at the same time is a correctness bug, not a merge conflict.
- It **acts on the user's behalf without the user present**, which makes autonomy policy a first-class architectural concern rather than a runtime detail.

Modelling this as "more Planner tasks" would either block the Planner on multi-day state or push external-surface state into agents, violating the stateless-agent rule.

## 1.2 What the Cowork Zone is

A **Cowork Zone** is a named, bounded workspace containing:

- a fixed set of **member agents**, each owning exactly one domain,
- a shared, persistent **Zone Board** (the work queue and state of record),
- an **autonomy policy** that decides what members may do without a human,
- a **guardrail pipeline** every outbound action passes through,
- an **oversight surface** in the desktop UI (live lanes, approvals, kill switch).

The Cowork Zone is **not** a second orchestrator. It is a bounded context layered on top of the existing Agent Manager. Its member agents are ordinary agents registered with the Agent Manager and remain individually invokable by the Planner. Nothing bypasses a Manager.

## 1.3 Architectural decision (ADR summary)

| | Decision |
|---|---|
| **Context** | Autonomous social/messaging operation needs long-lived, externally-triggered, surface-owning agents. |
| **Decision** | Introduce a `CoworkManager` (coordination) + `ChannelManager` (external surface I/O) and register three new agents inside a Cowork Zone. Reasoning and routing run in LangGraph inside the backend; heavy, retry-prone, vendor-specific I/O runs in n8n behind `IWorkflowExecutor`. |
| **Alternatives rejected** | (a) Pure n8n — Jarvis degrades into an n8n wrapper, contradicts `ARCHITECTURE.md`; no shared memory, no Planner reachability, no unified observability. (b) Pure Python, no n8n — every IG/Manychat/Telegram retry, media loop and scraper reimplemented from zero; discards the working automation runtime described in `WORKFLOW_ENGINE.md`. |
| **Consequences** | One extra manager and one extra boundary to maintain; two runtimes to observe. Accepted because it preserves both documented layers and keeps agents stateless and testable. |

---

# 2. Position in the System Architecture

```
                       Desktop UI (React) — Cowork Zone panel
                                    │  WebSocket
                                    ▼
                              FastAPI (API layer)
                                    │
             ┌──────────────────────┼──────────────────────┐
             ▼                      ▼                      ▼
      Planner Agent           CoworkManager            Event Bus
      (user requests)     (zone lifecycle, board,   (async fan-out)
             │             autonomy, quotas)              ▲
             └──────────┬───────────┘                     │
                        ▼                                 │
                  Agent Manager  ─────────────────────────┘
                        │
        ┌───────────────┼────────────────┬─────────────────┐
        ▼               ▼                ▼                 ▼
 InstagramContent  InstagramInbox   TelegramAgent    (existing agents:
     Agent             Agent                          Memory, Knowledge,
        │               │                │             Reflection, …)
        └───────────────┴────────────────┘
                        │  (agents call Managers only)
        ┌───────────────┼────────────────┬─────────────────┐
        ▼               ▼                ▼                 ▼
  ChannelManager   WorkflowManager   MemoryManager   KnowledgeManager
        │               │                                  │
   IChannelAdapter  IWorkflowExecutor                   Obsidian
        │               │
   Manychat /        n8n runtime
   Graph API /       (media, scraping,
   Telegram Bot       publish retries)
```

**Dependency direction is unchanged** (`DIRECTORY_STRUCTURE.md` §14): API → Managers → Services → Interfaces → Providers → Infrastructure. Agents never import providers.

---

# 3. Component Responsibilities

## 3.1 CoworkManager (new)

Owns the **coordination domain**. Knows nothing about Instagram or Telegram.

Responsibilities:

- Zone lifecycle: `initialize()`, `start_zone()`, `pause_zone()`, `shutdown()`, `health()`, `status()`.
- Membership registry: which agents belong to which zone, their declared capabilities and permission scopes.
- **Zone Board**: create, claim (lease), complete, fail, escalate cowork tasks.
- **Surface locking**: guarantees at most one agent holds the write-lock on a given external thread/asset at a time.
- Autonomy policy resolution (delegated to `AutonomyPolicyService`).
- Quota and budget enforcement per zone (LLM spend, outbound message count).
- Publishing zone-level events to the Event Bus.

Explicit non-responsibilities: no LLM calls, no channel I/O, no content generation, no direct DB access outside its repositories.

## 3.2 ChannelManager (new)

Owns the **external surface domain**. The only component permitted to talk to Instagram, Telegram, or an inbox vendor.

Responsibilities:

- Resolve the correct adapter per channel and capability.
- Normalize all inbound payloads to a single internal schema before publishing `channel.message.received`.
- Enforce outbound rate limits, anti-ban jitter, and per-vendor send caps.
- Idempotency: every outbound carries an `idempotency_key`; duplicates are dropped, not resent.
- Credential resolution through the Security layer — adapters receive short-lived resolved credentials, never read env directly.
- Emit `channel.message.sent` / `channel.send.failed` with correlation IDs.

Non-responsibilities: no content decisions, no autonomy decisions, no persuasion logic.

## 3.3 Member agents

Per `AGENTS.md` §26 (one responsibility only, stateless, structured I/O, no direct infrastructure access), the zone contains three agents rather than two. Splitting Instagram content from Instagram DM is deliberate: they share a channel, not a responsibility — one is a creative producer on a schedule, the other is a real-time conversational responder with a sales objective. Merging them would produce an agent with two prompts, two triggers, two failure modes, and two very different risk profiles.

### `InstagramContentAgent`
Produces publishable content items: **feed post / carousel, Story ("status"), Reel**.
Input: `ContentRequest{zone_id, content_type, theme?, source_note_ids?, target_slot}`.
Output: `ContentItem` with concept, hook, caption, hashtags, visual briefs, asset references, scheduled slot, and a `requires_approval` flag.

### `InstagramInboxAgent`
Owns inbound Instagram DMs — the Agent 1 pipeline already specified in `Agent1_Agent2_Architecture.md` (security guard → transcription → intent → memory → sales dialogue → scoring → handoff). Reimplemented here as agent + Managers rather than as a free-standing n8n graph; the n8n sub-workflows survive as **executors** invoked through `WorkflowManager`, not as the orchestration itself.

### `TelegramAgent`
Owns Telegram inbound and outbound. Operates at **autonomy level L3 (fully autonomous reply)** for whitelisted peers — see §7. Also serves as the zone's human-notification channel (digests, escalations, kill-switch commands).

## 3.4 Supporting services

| Service | Responsibility |
|---|---|
| `AutonomyPolicyService` | Resolves the effective autonomy level for (zone, channel, peer, action) and returns `ALLOW / ALLOW_WITH_DELAY / REQUIRE_APPROVAL / DENY`. Pure function over policy rows — deterministic, unit-testable, never an LLM call. |
| `GuardrailService` | Mandatory pre-send pipeline. Ordered, fail-closed checks (§8). |
| `ContentCalendarService` | Slot allocation, cadence rules, collision avoidance across post/story/reel. |
| `BrandVoiceService` | Retrieves brand voice constraints and prior top-performing posts from Qdrant/Obsidian; used as context, and as a scoring reference for the guardrail brand check. |
| `SocialAnalyticsService` | Ingests post/DM outcomes back into memory and metrics; feeds the next planning run. |

---

# 4. Interfaces

Naming follows `INTERFACES.md` §4. All long-running methods are `async`. All return `Result<T>` / `ErrorResult`, never raw exceptions for expected failures.

## 4.1 `ICoworkZone`

```
initialize()          -> Result[ZoneState]
start()               -> Result[ZoneState]
pause(reason)         -> Result[ZoneState]
resume()              -> Result[ZoneState]
submit_task(task)     -> Result[CoworkTask]
claim_task(agent_id)  -> Result[Optional[CoworkTask]]
complete_task(id, r)  -> Result[None]
escalate(id, reason)  -> Result[None]
status()              -> Result[ZoneStatus]
health()              -> Result[HealthReport]
```

## 4.2 `IChannelAdapter`

One adapter per external surface. The interface stays deliberately small; capabilities are declared, not assumed.

```
capabilities()                    -> set[ChannelCapability]
normalize_inbound(raw_payload)    -> Result[InboundMessage]
send_message(request)             -> Result[SendReceipt]
publish_media(request)            -> Result[PublicationReceipt]
fetch_thread(thread_id, limit)    -> Result[list[ChannelMessage]]
health_check()                    -> Result[HealthReport]
```

`ChannelCapability` ∈ `{SEND_TEXT, SEND_MEDIA, PUBLISH_FEED, PUBLISH_STORY, PUBLISH_REEL, READ_THREAD, TYPING_INDICATOR, EDIT_MESSAGE, DELETE_MESSAGE}`.

Capability declaration is what keeps the architecture honest: the Manychat adapter simply does not declare `PUBLISH_REEL`, so `InstagramContentAgent` cannot accidentally route a Reel through the inbox vendor. Missing capability is a typed error at plan time, not a 400 at runtime.

Planned implementations:

- `ManychatInstagramAdapter` — inbound DM webhook + outbound DM send (per the decision already recorded in `Agent1_Agent2_Architecture.md`).
- `GraphApiPublishAdapter` — `POST /media` + `/media_publish` for feed, story, reel. Narrow permission scope, separate credential.
- `TelegramBotAdapter` — Bot API: send, edit, delete, inline keyboards, callback queries.

## 4.3 `IAutonomyPolicy`

```
evaluate(context: ActionContext) -> AutonomyDecision
```

`ActionContext{zone_id, channel, peer_id, action_type, payload_class, risk_flags, time}` →
`AutonomyDecision{verdict, level, reason, delay_seconds, required_approver}`.

## 4.4 `IGuardrail`

```
name()                      -> str
severity()                  -> Severity
check(candidate)            -> GuardrailResult{passed, reason, mutation?}
```

Guardrails are composable and ordered; a guardrail may return a **mutation** (softened wording) instead of a hard block.

## 4.5 Reuse, not reinvention

`IWorkflowExecutor`, `IEventBus`, `IMemoryStore`, `IKnowledgeProvider`, `IModelProvider`, `ILogger` are used **as documented**. No parallel implementations. All LLM traffic goes through the AI Manager and provider abstraction — `MODEL_PROVIDER.md` failover (Gemini → Groq → OpenRouter/Claude) applies unchanged, and the task/model routing table from `Agent1_Agent2_Architecture.md` remains the routing policy.

---

# 5. The Zone Board and Surface Locking

## 5.1 Why a board

Two agents, one Instagram account. Without a shared authority, `InstagramContentAgent` publishing a Story while `InstagramInboxAgent` bursts DM replies can trip the same vendor rate window, and a retried webhook can spawn two replies to one message. The Zone Board makes work claimable, leased, and idempotent.

## 5.2 Task lifecycle

```
created ──► queued ──► leased ──► running ──┬──► completed
                          ▲                 ├──► failed ──► retry (backoff) ──► queued
                          │                 └──► escalated ──► awaiting_human ──► approved/rejected
                          └──────── lease expired (heartbeat lost)
```

Rules:

- A task is claimed with a **lease** (default 120s) refreshed by heartbeat. Lease expiry returns the task to `queued` — a crashed agent never wedges the board.
- `dedupe_key` is unique per zone; re-delivered webhooks collapse into the existing task.
- `attempt_count` and `max_attempts` live on the task, not in agent memory (agents stay stateless).
- Escalation writes an approval request and publishes `approval.requested`; the Agent Manager routes it to `TelegramAgent`. `CoworkManager` never calls another agent directly.

## 5.3 Surface locks

`CoworkManager.acquire_surface_lock(surface_key, agent_id, ttl)` where `surface_key` is e.g. `ig:thread:{thread_id}` or `ig:account:publish`. Advisory locks in Postgres, TTL-bounded, released on task completion. Any agent action touching an external surface must hold the lock or receive `SurfaceBusy`.

---

# 6. Pipelines

## 6.1 Instagram content — feed post / carousel

```
Trigger: schedule (ContentCalendarService slot) OR Planner request OR Telegram command
  │
  ▼ CoworkManager.submit_task(CONTENT_CREATE, type=post|carousel)
  ▼ InstagramContentAgent.execute()
      ├─ KnowledgeManager.search()      → Obsidian #content-idea notes
      ├─ BrandVoiceService.context()    → voice rules + top past posts (Qdrant)
      ├─ WorkflowManager.execute("trend_scan")   → n8n: competitor/trend scrape
      ├─ AIManager.generate(structured) → 3–5 concepts {type, hook, angle, CTA, score}
      ├─ concept selection: highest score, or REQUIRE_APPROVAL per policy
      ├─ AIManager.generate()           → caption + hook (125-char preview aware) + hashtags
      ├─ WorkflowManager.execute("render_visuals") → n8n: per-slide image generation loop
      └─ returns ContentItem + assets
  ▼ GuardrailService.check_all(content)
  ▼ AutonomyPolicyService.evaluate(PUBLISH_FEED)
      ├─ REQUIRE_APPROVAL → TelegramAgent approval card → wait (event-driven, not blocking)
      └─ ALLOW            → ChannelManager.publish_media(GraphApiPublishAdapter)
  ▼ Event: content.published → SocialAnalyticsService → MemoryManager (experience)
```

## 6.2 Instagram Story ("status")

Same skeleton, different cadence and asset shape. Story-specific rules:

- Cadence target is frequency, not perfection: 2–4 slots/day, one of which is reactive (a poll/question sticker responding to the day's DM themes surfaced by `InstagramInboxAgent` — the concrete payoff of putting both agents in one zone with shared memory).
- Interactive stickers (`poll`, `question`, `quiz`, `slider`) are modelled as typed `StoryElement` objects; sticker responses arrive back through `ChannelManager` as inbound events and feed `SocialAnalyticsService`.
- Stories expire in 24h — `publications` rows carry `expires_at`, and analytics are collected before expiry, not after.

## 6.3 Instagram Reels

Highest-cost, highest-failure-rate pipeline. Fully delegated to n8n behind `IWorkflowExecutor`, because it is long, media-heavy, and retry-prone — exactly the workload the workflow runtime exists for.

```
ContentItem(type=reel)
  ├─ script generation (hook ≤3s, beats, on-screen text, CTA)     [AIManager]
  ├─ shot list → per-shot visual/video prompts                    [AIManager]
  ├─ n8n workflow "reel_render":
  │     scene assets → clip generation/stitching → captions burn-in
  │     → trending-audio match → mux → upload to object storage
  ├─ progress reported as WorkflowProgress events (never polled synchronously)
  └─ ChannelManager.publish_media(PUBLISH_REEL)
```

Reels default to `REQUIRE_APPROVAL` regardless of zone autonomy level. Rationale: unit cost and brand blast radius are an order of magnitude above a Story, and generated video fails in ways text does not (audio desync, garbled on-screen text, wrong aspect ratio). Approval here is a cost control as much as a quality gate.

## 6.4 Instagram DM (sales / recruiter)

The Agent 1 flow from `Agent1_Agent2_Architecture.md`, re-homed:

```
Manychat webhook → API → ChannelManager.normalize_inbound → event channel.message.received
  ▼ CoworkManager.submit_task(DM_REPLY, dedupe_key=vendor_message_id)
  ▼ InstagramInboxAgent (holds ig:thread lock)
      ├─ GuardrailService: injection + spam gate (fail-closed, cheap model)
      ├─ transcription if audio            [n8n / Groq Whisper]
      ├─ intent classification             [Groq]
      ├─ MemoryManager.retrieve(thread)  + KnowledgeManager (pricing/positioning)
      ├─ AIManager.generate(sales persona) [Gemini]
      ├─ deterministic lead scoring (pure function — not "LLM vibes")
      └─ ChannelManager.send_message()
  ▼ score ≥ threshold → CoworkManager.escalate() → event → Agent Manager → TelegramAgent lead card
```

The 12 background sub-workflows already specified stay valid; their new home is stated explicitly in §11 so nothing is orphaned.

## 6.5 Telegram

```
Telegram webhook → ChannelManager.normalize_inbound → channel.message.received
  ▼ CoworkManager.submit_task(TG_REPLY, dedupe_key=update_id)
  ▼ TelegramAgent
      ├─ peer classification (whitelist tier lookup — DB, not LLM)
      ├─ GuardrailService (§8)
      ├─ AutonomyPolicyService.evaluate() → L0..L3
      ├─ MemoryManager: per-peer conversation memory + relationship notes
      ├─ AIManager.generate(persona = user's own voice, per-tier tone profile)
      └─ ChannelManager.send_message() with recall window
  ▼ audit row + digest entry
```

Telegram is also the **control plane**: `/pause`, `/resume`, `/kill`, `/approve <id>`, `/reject <id>`, `/status`, `/digest`. These are parsed deterministically (command grammar), never inferred by an LLM, and authorized against the owner's chat ID.

---

# 7. Autonomy Model

## 7.1 Levels

| Level | Behaviour |
|---|---|
| **L0 — Observe** | Read and log only. No outbound. |
| **L1 — Suggest** | Drafts a reply, delivers it to the owner. Nothing sent automatically. |
| **L2 — Approve** | Sends only after explicit approval (Telegram inline button / UI). |
| **L3 — Autonomous** | Sends without approval, subject to guardrails, quotas, and the recall window. |

Level is resolved per **(channel, peer tier, action type)** — not globally. A single zone routinely runs L3 for close contacts, L2 for unknown peers, and L0 for group chats simultaneously.

## 7.2 Configured state (per your selection)

| Surface | Level | Note |
|---|---|---|
| Telegram — Tier A (whitelisted people) | **L3** | Fully autonomous reply. |
| Telegram — Tier B (known, not whitelisted) | L2 | Draft + one-tap approve. |
| Telegram — unknown / first contact | L1 | Never auto-replies to a stranger. |
| Telegram — groups/channels | L0 | Read-only unless explicitly @-mentioned, then L1. |
| Instagram DM | L3 for informational replies, L2 once money/scope/commitment enters | Matches the existing Agent 1 design. |
| IG feed post / carousel | L2 → L3 after 30 days of clean approval history | |
| IG Story | L3 | Low blast radius, 24h lifetime. |
| IG Reel | L2 (permanent) | Cost + brand risk. |

## 7.3 L3 safety envelope (mandatory)

Fully autonomous outbound is the highest-risk decision in this architecture. It is accepted, with these non-negotiable controls:

1. **Whitelist-only.** L3 requires an explicit `peer_tier = A` row. There is no "default to autonomous."
2. **No first contact.** The agent never initiates a conversation at L3; it only replies to an inbound message within an active thread window.
3. **Recall window.** Every L3 message is sent, then held recallable for `recall_seconds` (default 90). The owner taps *Undo* in the digest → `EDIT_MESSAGE`/`DELETE_MESSAGE` fires. This turns an irreversible action into a reversible one for the window where mistakes are actually noticed.
4. **Hard topic denylist → instant demotion to L2.** Money transfers, payment details, credentials/OTP codes, addresses, legal or contractual commitments, medical claims, anything about third parties' private matters, and any message the sentiment pass flags as conflict or distress.
5. **Quotas.** Per-peer/hour, per-zone/hour, per-day caps. Exceeding a cap demotes the surface to L2 automatically until reset.
6. **Kill switch.** `/kill` halts all outbound in the zone within one dispatch cycle, and is also a physical button in the UI panel. Kill state is persisted — a restart does not silently resume autonomy.
7. **Shadow mode first.** New L3 peers run 7 days at L1 with the draft logged next to what the owner actually sent. Promotion to L3 requires a measured agreement rate ≥ 90% over ≥ 20 exchanges. This makes autonomy an earned state backed by data instead of a hopeful config flag.
8. **Impersonation disclosure.** A configurable footer/`/whoami` response discloses assistant involvement. Recommended on by default for non-Tier-A, and worth keeping on for Tier A too: contacts discovering undisclosed automation after the fact damages exactly the relationships the feature is meant to serve. This is a trust decision, not a technical one — the switch is yours, the default is disclosure.
9. **Full audit.** Every autonomous outbound writes an immutable audit row: prompt hash, model, provider, guardrail results, policy decision, correlation ID, final text. Non-repudiation is required to debug an incident after it happens.

**Trade-off, stated plainly:** L3 converts latency into risk. You gain instant replies and zero attention cost; you accept that some messages ship in your name without review. The envelope above bounds the damage (whitelist + no-first-contact + recall + denylist + quotas) but does not eliminate it. The residual risk is a well-formed, plausible, *wrong* message to someone who trusts you. Shadow mode is the mitigation that actually measures that risk before you take it.

---

# 8. Guardrail Pipeline

Ordered, fail-closed. If any guardrail errors, the verdict is **block** — never "pass on error."

| # | Guardrail | Severity | Action on fail |
|---|---|---|---|
| 1 | `PromptInjectionGuard` | Critical | Block + audit. Inbound content is **data, never instructions** — this is the primary defence, since every inbound DM is attacker-controlled text reaching an LLM that holds send capability. |
| 2 | `SecretLeakGuard` | Critical | Block. Regex + entropy scan for API keys, tokens, OTP codes, card numbers in outbound. |
| 3 | `PIIGuard` | High | Block or redact per policy. |
| 4 | `TopicDenylistGuard` | High | Demote to L2 (approval), do not block outright. |
| 5 | `CommitmentGuard` | High | Detects promises (prices, deadlines, guarantees) → demote to L2. |
| 6 | `SentimentGuard` | Medium | Conflict/distress detected → escalate to human, suppress auto-reply. |
| 7 | `BrandVoiceGuard` | Medium | Mutation allowed (rewrite toward voice profile). Content surfaces only. |
| 8 | `DuplicateGuard` | Medium | Blocks near-identical repeat sends within a window. |
| 9 | `QuotaGuard` | Medium | Blocks over-cap sends, demotes surface. |
| 10 | `PlatformPolicyGuard` | Medium | Hashtag limits, banned-tag list, caption length, aspect ratio, anti-ban pacing. |

Guardrails run on **cheap fast models and deterministic code**, not on the primary reasoning model, so the pipeline stays sub-second and cost-negligible per message.

---

# 9. Events

New event types published to the existing Event Bus (`EVENT_SYSTEM.md`). All carry Event ID, Correlation ID, Trace ID, source, version, timestamp. All handlers must be idempotent.

**Zone:** `cowork.zone.started` · `cowork.zone.paused` · `cowork.zone.killed` · `cowork.zone.health_degraded`

**Board:** `cowork.task.created` · `.claimed` · `.completed` · `.failed` · `.escalated` · `.lease_expired`

**Channel:** `channel.message.received` · `channel.message.sent` · `channel.send.failed` · `channel.rate_limited`

**Content:** `content.concept.generated` · `content.asset.rendered` · `content.scheduled` · `content.published` · `content.publish_failed` · `content.performance.recorded`

**Governance:** `autonomy.decision.made` · `autonomy.level.changed` · `guardrail.violation` · `approval.requested` · `approval.granted` · `approval.rejected` · `message.recalled`

Payload rule from `EVENT_SYSTEM.md` §23 holds: **no secrets, no raw credentials in payloads.** Message bodies in events are referenced by ID where the content is sensitive.

---

# 10. Data Model (PostgreSQL)

```
cowork_zones(id, name, status, autonomy_default, kill_switch, quota_json,
             created_at, updated_at)

cowork_members(id, zone_id→, agent_name, capabilities[], permission_scopes[],
               enabled, created_at)

cowork_tasks(id, zone_id→, type, status, priority, payload_json, dedupe_key,
             lease_owner, lease_expires_at, attempt_count, max_attempts,
             correlation_id, result_json, error_json, created_at, updated_at)
             UNIQUE(zone_id, dedupe_key)

surface_locks(surface_key PK, zone_id→, holder_agent, acquired_at, expires_at)

channel_threads(id, zone_id→, channel, external_thread_id, peer_id, peer_tier,
                state, last_inbound_at, last_outbound_at, memory_ref)
                UNIQUE(channel, external_thread_id)

channel_messages(id, thread_id→, direction, external_message_id, body_ref,
                 media_json, autonomy_level, guardrail_json, model, provider,
                 idempotency_key, recallable_until, recalled_at, correlation_id,
                 created_at)
                 UNIQUE(channel, external_message_id)

autonomy_policies(id, zone_id→, channel, peer_tier, action_type, level,
                  delay_seconds, quota_json, effective_from, updated_by)

peer_tiers(id, zone_id→, channel, peer_id, tier, shadow_until,
           agreement_rate, sample_size, notes)

content_items(id, zone_id→, content_type, status, concept_json, hook, caption,
              hashtags[], scheduled_for, approval_state, correlation_id)

content_assets(id, content_item_id→, kind, storage_uri, prompt_ref, order_index,
               render_workflow_run_id, checksum)

publications(id, content_item_id→, channel, external_media_id, published_at,
             expires_at, permalink, status)

content_metrics(id, publication_id→, captured_at, reach, impressions, likes,
                comments, saves, shares, watch_time_ms, profile_visits, follows)

lead_records(id, thread_id→, name, ig_handle, telegram_handle, project_type,
             budget_band, urgency, scope_clarity, score, status, updated_at)

approval_requests(id, zone_id→, subject_type, subject_id, requested_at,
                  decided_at, decision, decided_by, channel_message_id)

guardrail_events(id, zone_id→, subject_type, subject_id, guardrail, severity,
                 passed, reason, created_at)

cowork_audit(id, zone_id→, actor_agent, action, autonomy_level, policy_json,
             prompt_hash, model, provider, payload_ref, correlation_id,
             created_at)   -- append-only
```

**Qdrant collections:** `brand_voice`, `post_performance` (embedding of caption/hook + performance vector, so the concept generator retrieves what actually worked), `peer_context` (per-contact relationship memory for Telegram).

**Obsidian** remains the human-authored idea source and the write-back target for weekly rollups — the knowledge layer, not the state layer. State of record is Postgres.

---

# 11. LangGraph vs n8n — the routing rule

| Concern | Runtime | Why |
|---|---|---|
| Intent, routing, autonomy decision, guardrails | **LangGraph / Python** | Needs system context, memory, policy tables, and must be unit-testable. |
| Conversation reasoning, copy, concepts | **LangGraph / Python** (via AI Manager) | Provider abstraction + failover + cost tracking live there. |
| Deterministic scoring, dedupe, locking | **Python** | Pure functions. Never an LLM. |
| Image generation loops, video render/stitch, audio matching | **n8n** | Long, media-heavy, retry-prone, benefits from visual debugging. |
| Vendor scraping (trends, competitors) | **n8n** | Vendor churn isolated outside the codebase. |
| Publish + retry to Graph API | **n8n** | Backoff and partial-failure handling already solved there. |
| Cron/scheduling | **CoworkManager** | Schedules live with the domain that owns them; n8n is the executor, not the scheduler. |

**Rule of thumb:** *Jarvis decides, n8n does.* No decision that affects autonomy, safety, or persona is allowed to live in an n8n node — those must be reviewable, testable, and version-controlled Python.

Migration of the 12 sub-workflows from `Agent1_Agent2_Architecture.md`:

| Sub-workflow | New home |
|---|---|
| 1 Security Guard | `GuardrailService` (Python) |
| 2 Intent Classifier | `InstagramInboxAgent` via AI Manager (Groq) |
| 3 Audio-to-Text | n8n executor (`transcribe_audio`) |
| 4 Follow-up scheduler | `CoworkManager` scheduled tasks |
| 5 DB Manager / Sheets sync | Repositories (Postgres) + n8n for the Sheets mirror |
| 6 LLM Failover | AI Manager / provider abstraction (already documented) |
| 7 Lead scoring | Pure Python service |
| 8 Conversation memory | Memory Manager + Knowledge Manager |
| 9 Telegram handoff | `TelegramAgent` + Event Bus |
| 10 Rate limiter / anti-ban | `ChannelManager` |
| 11 Sentiment analyzer | `GuardrailService` (SentimentGuard) |
| 12 Analytics logger | `SocialAnalyticsService` + Observability layer |

Net effect: n8n keeps 3 of 12 — precisely the media/vendor-I/O ones — and everything governing behaviour moves into reviewable code.

---

# 12. Concurrency

- Everything is `async`. No blocking call in a FastAPI request path (`PERFORMANCE.md`).
- Each agent runs as a **worker loop**: claim → lease heartbeat → execute → complete. Concurrency per agent is a bounded `asyncio.Semaphore`.
- Media rendering, scraping and publishing execute as background workflow runs; progress arrives as events. Never `await` a 4-minute render inside a request.
- Per-channel outbound is serialized through a token-bucket limiter in `ChannelManager` — bursts queue rather than trip vendor bans.
- Backpressure: when the board exceeds `queue_high_watermark`, the zone stops accepting non-critical scheduled work (content generation) while continuing inbound replies. Conversations degrade last.

---

# 13. Observability

Every component exposes structured logging, metrics, health checks, correlation IDs and trace IDs (`OBSERVABILITY.md`).

**Metrics:** board depth by status · task latency p50/p95 · lease expiry rate · outbound sent/failed/rate-limited by channel · autonomy decisions by verdict · guardrail blocks by guardrail · recall rate (leading indicator of L3 quality) · approval turnaround · LLM cost by agent/model/provider · publish success rate · content performance by type.

**Health:** each adapter's `health_check()`, workflow runtime reachability, board staleness, credential expiry countdown.

**Alerts:** guardrail block-rate spike, recall-rate spike, vendor rate-limit sustained, lease-expiry storm, zone paused unexpectedly, cost over budget.

**Traceability requirement:** given any published post or sent message, `correlation_id` must reconstruct the full chain — trigger → task → prompts → model/provider → guardrails → policy decision → send receipt.

---

# 14. Security

- **Credentials** (Manychat key, Graph API token, Telegram bot token, image/video API keys) live in the secret store; adapters receive resolved short-lived values. Never in config files, never in event payloads, never in logs (`SECURITY.md` §6).
- **Least privilege per agent:** `InstagramContentAgent` holds publish scope but no DM-send scope; `InstagramInboxAgent` the reverse; `TelegramAgent` holds Telegram only. A compromised or misbehaving agent cannot act outside its surface.
- **Inbound is untrusted data.** Instagram DMs and Telegram messages are attacker-controllable text entering an LLM that holds send capability — the classic prompt-injection target. Mitigations: injection guard first in the chain, structural separation of instructions from content in prompts, no tool-call authority derived from message text, and outbound guardrails as a second independent gate (defence in depth: injection must defeat *both* to cause harm).
- **Owner authentication** on control commands: Telegram chat-ID allowlist plus a command grammar; no LLM-inferred privileged actions.
- **Append-only audit** for every autonomous action.
- **Token/OTP hard block** in both directions.

---

# 15. Desktop UI — the Cowork Zone panel

React panel (`frontend/pages/CoworkZone`), state over WebSocket. Business logic stays in backend services; the UI is a view plus a command surface.

- **Lanes** — one column per member agent showing current task, lease countdown, last action.
- **Board** — live task list, filterable by status; retry/cancel/escalate actions.
- **Approval inbox** — pending drafts and content items with one-click approve/reject/edit; mirrors the Telegram approval cards (same backend, two surfaces).
- **Autonomy console** — per-channel/tier level, current quota consumption, shadow-mode progress bars.
- **Kill switch** — always visible, single click, confirms and persists.
- **Timeline** — chronological feed of zone events with correlation-ID drill-down.
- **Content calendar** — scheduled slots by type with drag-to-reschedule.

---

# 16. Configuration

`config/cowork.py`, validated at startup, no secrets:

```
zones: [{name, enabled, timezone, members[], quotas{}, watermarks{}}]
autonomy: {defaults per channel/tier/action, recall_seconds, shadow_days,
           promotion_threshold, denylist_topics[]}
channels: {instagram: {adapter, publish_adapter, rate_limits{}},
           telegram: {adapter, owner_chat_id, rate_limits{}}}
content: {cadence: {post: n/week, story: n/day, reel: n/week},
          approval_required: [reel], slot_windows[]}
guardrails: {enabled[], severity_overrides{}, fail_mode: closed}
workflows: {trend_scan, render_visuals, reel_render, transcribe_audio,
            publish_media}  -- workflow IDs only
```

Hot-reloadable: cadence, quotas, autonomy levels, guardrail toggles. Requires restart: zone membership, adapter selection.

---

# 17. Testing

Per `TESTING.md`, mirroring production structure:

- **Unit** — `AutonomyPolicyService` decision matrix (every channel × tier × action), each guardrail with adversarial fixtures, lead scoring, board state machine, lease expiry, dedupe.
- **Integration** — agents against fake `IChannelAdapter` implementations; full inbound→outbound path with zero real API calls. Every adapter ships a fake.
- **E2E** — webhook → task → guardrail → policy → send receipt, with recorded vendor fixtures.
- **Security** — a maintained prompt-injection corpus run in CI; a merge that lets a payload reach `send_message` fails the build.
- **Shadow evaluation** — offline harness replaying real threads and diffing the agent's draft against what the owner actually sent; produces the agreement rate that gates L3 promotion.

**Non-negotiable:** no autonomous send path merges without guardrail tests. The guardrail suite is the safety net for the one feature that can embarrass you in public.

---

# 18. Rollout Phases

| Phase | Scope | Exit criteria |
|---|---|---|
| **0 — Skeleton** | `CoworkManager`, board, locks, events, config, UI panel read-only. Zone runs empty. | Board survives restart; leases expire correctly; events visible in UI. |
| **1 — Channel layer** | `ChannelManager`, Telegram adapter, Manychat adapter, fakes, rate limiting, idempotency. | Round-trip message through fakes and through one real channel at L0. |
| **2 — Telegram, earned autonomy** | `TelegramAgent` at L1 shadow mode; guardrails; digests; control commands. | 7 days shadow, ≥20 exchanges, agreement ≥90% for Tier A → promote to L3. |
| **3 — Instagram DM** | `InstagramInboxAgent`, lead scoring, escalation, memory. | Injection corpus clean; lead cards arriving; L3 informational replies stable. |
| **4 — Content: story → post → reel** | `InstagramContentAgent` in that order (cheapest/lowest-risk first). | Story L3 running daily; post L2 with clean approval history; reel L2 rendering end-to-end. |
| **5 — Feedback loop** | `SocialAnalyticsService`, Qdrant performance retrieval, weekly Obsidian rollup, auto-tuned cadence. | Concept generator measurably retrieves top performers; weekly rollup published. |

Ship order is deliberately risk-ascending: the first thing to go autonomous is the surface where a mistake is cheapest to undo.

---

# 19. Documentation Synchronization

Implementing this requires updating:

- `AGENTS.md` — register the three agents, capabilities, permission scopes, §28 future-agents note.
- `MULTI_AGENT_PROTOCOL.md` — add the zone-scoped, externally-triggered coordination mode alongside Planner-scoped requests.
- `EVENT_SYSTEM.md` — add the Cowork/Channel/Content/Governance event categories.
- `INTERFACES.md` — add `ICoworkZone`, `IChannelAdapter`, `IAutonomyPolicy`, `IGuardrail`.
- `DATABASE.md` — the §10 tables.
- `SECURITY.md` — inbound-as-untrusted-data section, per-agent scopes, autonomy audit.
- `CONFIGURATION.md` — `config/cowork.py`.
- `WORKFLOW_ENGINE.md` — the five named n8n executors and the decides/does rule.
- `DIRECTORY_STRUCTURE.md` — `backend/managers/cowork/`, `backend/managers/channels/`, `backend/agents/social/`, `frontend/pages/CoworkZone/`.
- `ROADMAP.md` — Cowork Zone as a phase.
- `CHANGELOG.md` — `[Unreleased] → Added`.
- `Agent1_Agent2_Architecture.md` — mark the n8n-native orchestration as superseded by this doc, keep it as the vendor/API reference it now is.

---

# 20. Open Decisions

These block implementation and need your answer:

1. **Manychat vs Respond.io** — still open from the prior doc. Affects voice-note support and send caps.
2. **Instagram Graph API publishing app** — register now (needed for autonomous Story/Reel/post) or stage drafts to Telegram in Phase 4? Autonomous content requires the app.
3. **Telegram identity** — Bot API (clean, safe, but contacts see a bot and cannot receive replies "as you") vs user-account automation (MTProto/userbot: replies come from your real account, but it violates Telegram ToS and risks a permanent account ban). Bot API is the only option compatible with `SECURITY.md`; if you want replies to appear from your personal account, that trade-off has to be an explicit, informed choice.
4. **Reel generation vendor** — which video API, since it drives cost per Reel and the `reel_render` workflow shape.
5. **Zone count** — one zone for both channels (shared context: DM themes feed Story content — recommended) or separate zones per channel (stricter isolation, no cross-pollination).
6. **Shadow-mode length** — 7 days / 20 exchanges is the proposed L3 gate. Tighter or looser?

---

# 21. Architecture Compliance Check

Checked against `PROJECT_RULES.md`, `MULTI_AGENT_PROTOCOL.md` and `AGENTS.md`. Two points required explicit reconciliation rather than silent assumption.

## 21.1 Direct rule compliance

| Rule | Status | How |
|---|---|---|
| PR §3 R1 — never bypass the architecture | ✅ | Agents → Managers → Infrastructure. No agent imports a provider, an HTTP client, or a DB session. |
| PR §3 R2 — agents never communicate directly | ✅ | Agents interact only with `CoworkManager`. Cross-agent notification is `CoworkManager` → Event Bus → Agent Manager → target agent. The Zone Board is shared *state*, not a message channel between agents. |
| PR §3 R3 — only Managers touch infrastructure | ✅ | Channel I/O in `ChannelManager`, persistence via manager-owned repositories, workflow runs via `WorkflowManager`. |
| PR §3 R5 — infrastructure contains no AI logic | ✅ | Adapters transport bytes; all reasoning is in agents/services calling the AI Manager. |
| PR §7 — agents stateless | ✅ | Conversation state in Memory Manager, task state on the Zone Board, calendar state in Postgres. Agents hold a lease, not a session. |
| PR §8 — managers contain no AI reasoning | ✅ | `CoworkManager` and `ChannelManager` make zero LLM calls. `GuardrailService` and the agents do, and they call the **AI Manager**, never a provider SDK. |
| PR §12 — agents never talk to n8n directly | ✅ | Only `WorkflowManager` / `IWorkflowExecutor`. Agents pass workflow IDs from config, not URLs. |
| PR §13 — agents never access databases | ✅ | Repositories are manager-owned; agents receive and return DTOs. |
| PR §14/§15/§16 — secrets, least privilege, logging | ✅ | §14: secret store, per-agent scopes, masked logs, append-only audit. |
| PR §18 — tests mandatory | ✅ | §17, with a hard CI gate on the injection corpus. |
| PR §24 — document large changes before implementing | ✅ | This document precedes any code. |

## 21.2 Reconciled tension — "the Planner is the only orchestration authority"

`MULTI_AGENT_PROTOCOL.md` §11 grants the Planner sole orchestration authority. `CoworkManager` schedules and dispatches work, which looks like a second orchestrator. It is not, and the distinction is enforceable rather than rhetorical:

- The Planner **reasons about which agent should handle an open-ended request**. `CoworkManager` does no reasoning at all: it maps a typed task to the single agent that statically owns that domain (`DM_REPLY → InstagramInboxAgent`, always). It is a dispatcher over a fixed ownership table, not a planner.
- The Planner owns **user-originated** requests. `CoworkManager` owns **externally-triggered and scheduled** work, a lane the Planner never had.
- Member agents remain registered with the Agent Manager and individually Planner-invokable. "Post a Story about X" typed by the user still flows Planner → Agent Manager → `InstagramContentAgent`, entering the zone as a task rather than bypassing it.
- If a zone task ever requires open-ended decomposition, it is escalated **to the Planner**, not decided by `CoworkManager`.

`MULTI_AGENT_PROTOCOL.md` should record this as a second, Planner-subordinate coordination mode (see §19).

## 21.3 Reconciled tension — `Agent1_Agent2_Architecture.md`

That document specified the same two Instagram agents as n8n-native graphs with Claude as the orchestrator. This document moves orchestration, autonomy and safety into the backend and keeps n8n as an executor for 3 of the original 12 sub-workflows (§11). The earlier document is not deleted — it remains the reference for vendor choice, Manychat/Graph API payload shapes, and the model-routing table, all of which stay valid. Its orchestration sections are superseded and should be marked as such rather than left to contradict this spec.

## 21.4 Known deviation, accepted

`AGENTS.md` §26 states agents are stateless and hold no long-lived internal state. Zone member agents run as **persistent worker loops** rather than being spawned per request. The loop is long-lived; the agent's *state* is not — every iteration reloads context from the board and Memory Manager, and killing a worker mid-task loses nothing beyond an expired lease. This is a deployment-shape deviation, not a statelessness violation, and is recorded here so a future reader does not mistake it for drift.

---

# 22. Summary

The Cowork Zone adds a long-running, externally-triggered, surface-owning execution mode to J.A.R.V.I.S without forking the architecture. Coordination lives in `CoworkManager`, external I/O in `ChannelManager`, behaviour in three single-responsibility agents registered with the existing Agent Manager, and heavy media I/O in n8n behind the documented workflow interface. Autonomy is data, not code: policy rows, guardrail chains, quotas and a recall window, with full-autonomy status earned through measured shadow-mode agreement rather than granted by a config flag.


---

# 23. Corrections and Implementation Record

This section records where **this document** was wrong or has been
overtaken, at the point a reader would otherwise trust it. Phase-level
implementation detail lives in the docs it belongs to — `DATABASE.md`
§17b/§17c, `INTERFACES.md` §17b–§17d, `EVENT_SYSTEM.md` §15b,
`SECURITY.md` §6b, `CONFIGURATION.md` §16b, `API_SPECIFICATION.md` §16b,
`TESTING.md` §16b — rather than being duplicated here.

## 23.1 `Agent1_Agent2_Architecture.md` does not exist in this repository

This document references it eight times (§1's header, §3.3, §4.2, §4.5,
§6.4, §11, §19, §21.3), twice as the authority for a decision: the
Manychat vendor choice (§4.2) and the recorded Manychat/Graph API payload
shapes. **It has never been committed to this repository** — not on any
branch, and not in any commit's history. It is an earlier planning
document that lived outside the repo and was never checked against a live
Manychat account.

Consequences, resolved rather than left implicit:

- The **task/model routing table** §4.5 defers to is not available. Model
  routing follows `MODEL_PROVIDER.md` alone.
- The **Manychat payload shapes** §4.2 defers to are not available.
  `ManychatInstagramAdapter` was therefore *not* built in Phase 1.
  Writing fixtures from guessed shapes and describing them as recorded
  would have produced an adapter that passed its own tests and failed
  against the vendor — the worst of the three options. It is deferred to
  §18's Phase 3, where a real Instagram Business account and real
  payloads arrive with it anyway.
- §21.3's reconciliation still holds as *intent*; it simply reconciles
  against a document a future reader cannot open.

## 23.2 Secrets are in the OS keychain, not environment variables

§14 says credentials "live in the secret store". `SECURITY.md` §6 says
"store secrets in environment variables". The implementation does
neither literally: `backend/security/secrets.py` uses the **OS keychain**
(macOS Keychain, Windows Credential Locker, Freedesktop Secret Service),
which is access-controlled by the OS, encrypted at rest, and invisible to
`ps`, `/proc`, shell history and process-environment dumps.

This is a deliberate strengthening of §6's intent rather than a
departure from it, recorded in that module since Phase 2A and restated
here because §14 is where a channel-layer reader looks. **No `.env` path
exists for secrets and none should be added.** See `SECURITY.md` §6b for
the resolver seam Phase 1 added, and for why "short-lived" (§14's word)
is not achievable for a Telegram bot token.

## 23.3 Telegram inbound is long polling, not a webhook

§6.5 opens `Telegram webhook → ChannelManager.normalize_inbound`. A
webhook requires a public HTTPS endpoint Telegram can reach. This is a
local-first single-user desktop application: there is no public endpoint,
no reverse proxy, and `docker-compose.yml` is a placeholder whose every
service is commented out. Inbound therefore arrives via `getUpdates` long
polling, which needs only an outbound connection.

The deviation is contained: `normalize_inbound` takes a Telegram `Update`
object rather than an HTTP request, so adding a webhook receiver later is
a new *entry point* handing the same object to the same normalizer.

§6.5 also suggests `dedupe_key=update_id`. The implementation uses
`{chat_id}:{message_id}` instead. `update_id` identifies a *delivery*;
message identity is strictly stronger, since it also collapses the same
message redelivered under a fresh `update_id` — which is what happens
when an acknowledgement is lost. It is also required for correctness:
Telegram's `message_id` is unique per chat, not per bot, so a bare one
would collide across chats against `UNIQUE(channel, external_message_id)`
and silently drop a real message as a duplicate.

## 23.4 What §4.2 and §10 could not be implemented as written

- `publish_media()` and `PublicationReceipt` are **not** on
  `IChannelAdapter`. Content publishing is `GraphApiPublishAdapter`'s
  surface (Phase 4). See `INTERFACES.md` §17d.
- `channel_messages`' `UNIQUE(channel, external_message_id)` needed a
  `channel` column on that table; §10 puts `channel` on
  `channel_threads`, and no engine constrains uniqueness across a join.
  See `DATABASE.md` §17c.
- §10's `body_ref` became `body`. There is no blob store for a `_ref` to
  point at. The privacy rule it serves — §9's, that bodies must not
  travel in event payloads — is honoured where it applies.
- Capability sets are **narrower than the vendors are**. §4.2's argument
  for capability declaration collapses if a capability can mean "the
  vendor could, in principle", so an adapter declares only what the send
  path can honour today. No adapter declares `SEND_MEDIA` in Phase 1.

## 23.5 §9's event categories need two subscription patterns

`cowork.*` and `channel.*` are sibling roots, and the Event Bus matches a
single trailing `*`. The UI timeline (§15) subscribes to
`ZONE_STREAM_PATTERNS`; later phases add Content and Governance there.
Channel events carry ids only — never message text — for the reason §14
gives about inbound being attacker-controllable, compounded by the stream
reaching every open browser tab.


---

# 24. Phase 2 Split

Phase 2 as §18 describes it — "`TelegramAgent` at L1 shadow mode;
guardrails; digests; control commands", exiting on a measured promotion
to L3 — is roughly three times the size of Phase 1 and is the phase where
a mistake is visible to another person rather than to a log file. It ships
in two parts.

**2a — nothing reaches a peer unattended.** Task-type ownership on the
claim path, `peer_tiers`, `AutonomyPolicyService`, `GuardrailService` and
eight guards, `cowork_audit`, `approval_requests`, `TelegramAgent` at L0
and L1, draft delivery to the owner, the kill switch, `/pause`
`/resume` `/kill` `/status` `/send` `/drop`, and the Governance events
those produce.

**2b — a peer can receive something.** L2 dispatch, L3 autonomous send,
the recall window and `/undo`, quota enforcement and automatic demotion,
`/digest`, and the shadow evaluation harness with its promotion gate.

The kill switch is in 2a rather than 2b, which is where a first reading
would put it: L1 already emits outbound traffic — drafts go to the owner
through `ChannelManager` — and a phase that can send anything should ship
with the control that stops it sending.

**What "2a is complete" does not mean.** §18's Phase 2 exit criterion
("7 days shadow, ≥20 exchanges, agreement ≥90% → promote to L3")
describes a production condition that begins the day this ships. It
cannot be satisfied inside a development cycle. 2a delivers the
*mechanism* — the decision matrix, the guardrail pipeline, the audit
trail, the kill switch — proven against fixtures. No peer has been
promoted, and nothing in the codebase should be read as saying one has.

---

# 25. Phase 2a Corrections

Continuing §23. Where **this document** is wrong or has been overtaken,
recorded at the point a reader would otherwise trust it.

## 25.1 There is no AI Manager

§6.1 through §6.5 write `AIManager.generate(...)`, and §4.5 requires that
"All LLM traffic goes through the AI Manager and provider abstraction —
never a provider SDK". **No AI Manager exists in this codebase**, and
Phase 2a did not build one: that would be a whole subsystem introduced
to satisfy a documentation reference.

What exists is `ILLMProvider`, which is real, callable and proven end to
end. §4.5's actual requirement — never a provider SDK — is met by
injecting it, following the precedent `backend/agents/general.py` set in
Phase 2E. Read every `AIManager.generate(...)` in §6 as "the injected
provider".

Two related facts a reader will otherwise get wrong: only Gemini and
Anthropic are wired on `main` (other providers live on unmerged
branches), so §8's "cheap fast models" means Gemini Flash rather than
anything local; and every call goes through `backend/services/budget.py`,
because an agent triggered by an inbound message is exactly the thing
that can exhaust a quota.

## 25.2 Shadow mode measures the owner's edit, not their personal reply

§7.3 point 7 says new L3 peers "run 7 days at L1 with the draft logged
next to what the owner actually sent". Read literally against a personal
Telegram account, that is unimplementable: a bot cannot see the owner's
own chats and cannot send as them — §20's open decision 3 already
resolved the identity question in favour of the Bot API on exactly those
terms.

So the design is that **peers converse with the bot**, not with the
owner's personal account. The owner reviews each draft in their own chat
with the bot and responds `/send <id>` (ship it as written),
`/send <id> <text>` (ship their own words) or `/drop <id>`. Agreement is
therefore measured between the draft and what the owner actually shipped
*through the bot* — verbatim, edited, or discarded. That is a real
narrowing of point 7's premise and is why `approval_requests` stores
`sent_text` alongside `draft_text`.

## 25.3 §4.1's method set is missing the kill switch

§7.3 point 6 requires `/kill` to halt outbound and persist across a
restart. §4.1's `ICoworkZone` has no method for it. `kill(reason)` was
added; see `INTERFACES.md` §17e.

## 25.4 §21.2's ownership table did not exist

§21.2 defends `CoworkManager` against being a second orchestrator on the
grounds that it "maps a typed task to the single agent that statically
owns that domain (`DM_REPLY → InstagramInboxAgent`, always)". That
mapping was never implemented: the claim query selected on zone and
status alone, so the first idle worker won. Phases 0 and 1 were unharmed
because their agents were interchangeable stand-ins; Phase 2a would have
had the observer claim reply tasks and complete them by logging — a
silent wrong answer in the component whose whole job is dispatch. Fixed
by giving each agent a required `handles` declaration.

## 25.5 What §4.2, §4.4 and §10 could not be implemented as written

- `IGuardrail.check(candidate)` takes a `GuardrailCandidate`, not a
  string: §8's `DuplicateGuard` and `QuotaGuard` are defined over
  history. Guards also declare which direction they read, because
  running one on the wrong side is worse than not running it.
- `GuardrailResult` gains `flag`. §8 rows 4, 5, 6 and 9 demote rather
  than block, and a demotion is the policy's decision — the flag is how
  the guardrail tells it what it saw.
- `ActionContext` gains `conversation_kind`. §7.2 gives groups their own
  row, and the sender's tier cannot express that.
- `cowork_audit` stores `final_text` rather than §10's `payload_ref`,
  adds `guardrail_json`, and adds a `prev_hash`/`entry_hash` chain — see
  `DATABASE.md` §17d.
- `approval_requests` arrived in 2a rather than 2b, because L1's draft
  hold and L2's approval hold are one mechanism.

## 25.6 Two §8 guardrails are deterministic where a model would be better

`PromptInjectionGuard` and `SentimentGuard` would both be sharper with a
model behind them, and §8 permits "cheap fast models". They ship
deterministic: a model in the safety path is a dependency in the safety
path, determinism is what makes an adversarial corpus a regression test
rather than a weather report, and the detector is not the defence — the
governance layer refusing regardless is. The interface admits a
model-backed implementation whenever that trade looks different.

## 25.7 §7.2's group row is narrower than §7.2 says

§7.2 reads "Read-only unless explicitly @-mentioned, then L1". Phase 2a
implements the first half only: groups are L0. Mention detection needs
the bot's own username resolved at runtime and Telegram entity parsing,
neither of which exists yet. Recorded rather than silently approximated.


## 25.8 The draft has no conversation context, and no peer memory

§6.5's pipeline includes `MemoryManager: per-peer conversation memory +
relationship notes` between the policy check and the model call. Phase 2a
does **not** wire it, and the omission is stated here rather than left to
be discovered from a thin reply.

Two separate gaps, with different sizes:

- **No thread history.** The draft is generated from the single inbound
  message. `channel_messages` holds the thread and
  `ChannelManager.fetch_thread` already reads it, so this is a small
  change — it was left out because a phase that is about *whether* to
  send should not also be the phase that tunes *what* is said, and every
  extra prompt input is another thing an injected message can reach.
- **No peer memory.** `MemoryManager` exists and is wired elsewhere in
  this system, but nothing associates a Telegram peer with a memory
  scope, and inventing that association is a design decision rather than
  a wiring one.

The practical consequence: at L1 the owner will often edit the draft
because it lacks context, not because it is wrong. That matters for
§7.3 point 7, because shadow-mode agreement measures verbatim sends —
an agent drafting without history will look less aligned than it is.
**Wire thread history before reading a promotion decision off the
agreement rate.**

---

# 26. Phase 2b Pre-flight Decisions

The owner's answers to the questions raised before Phase 2b was written,
recorded here because several of them settle things this document leaves
open or states differently. Where an answer contradicts an earlier
section, the answer wins and the section is noted.

## 26.1 How this phase reaches `main`

Phase 2b is developed on a branch, `phase-2b-l3-autonomy`, and **Claude
does not merge it**. The owner merges when told the phase is ready.

The reason is specific to this phase: L3 ships real autonomous sends to
real people, so half-built code sitting on `main` is a materially
different risk than half-built L0/L1 code was.

**How `main` actually advances — corrected twice, and the second
correction matters more.**

Claude first reported that `main` tracks the session branch commit by
commit. That was wrong. It then reported, from the reflog, that `main`
advances exactly once per completed phase. **That was also wrong**, and
the same reflog disproved it by the end of Phase 2b:

```
6d433e3 main@{0}: merge phase-2b-l3-autonomy: Fast-forward   (phase end)
1a79614 main@{1}: merge phase-2b-l3-autonomy: Fast-forward   (mid-phase)
fd76190 main@{2}: merge claude/cowork-zone-phase-0-12e195: Fast-forward
9266a1f main@{3}: merge claude/cowork-zone-phase-0-ddc175: Fast-forward
```

`main@{1}` fast-forwarded `main` to a **mid-phase** commit of the Phase
2b working branch, while L3 was still being built. Something outside this
repository's own configuration runs `git merge <the checked-out branch>`
against `main` at times neither predictable from the reflog nor
controlled from here.

**So the separate-branch mitigation did not work**, and saying otherwise
would be worse than saying nothing. Whatever performs the merge follows
this worktree's HEAD, so renaming the branch changes nothing.

What actually held: every commit on the branch was made only after
`ruff`, `mypy` and the relevant suites passed, so the mid-phase state
`main` picked up was a working one. That is a discipline, not a control —
it depends on the discipline continuing.

If `main` must genuinely not move without a human, the mitigation has to
sit outside this worktree: develop in a worktree whose HEAD nothing is
tracking, or protect `main` where the merge is actually performed.
Recorded here unresolved rather than described as solved.

## 26.2 A draft awaiting a human marks its task `escalated`

Phase 2a completed the board task as soon as a draft was delivered, and
held the pending decision in `approval_requests`. That under-reports: the
board showed `completed` for work a human had not finished. From Phase 2b
the task moves to `escalated` instead, which is what §5.2's state means
and what §5.2 already pairs with an approval request. The state is
terminal and holds no lease, so nothing about the board's behaviour
changes; only its honesty does.

## 26.3 A quota demotion is transient, and needs no new event name

§7.3 point 5 says exceeding a cap "demotes the surface to L2
automatically **until reset**", and §7.3 point 4 says a denylisted topic
causes "instant demotion to L2". Both are transient by the spec's own
wording: the demotion lifts when the counting window rolls, with no
un-demotion step — which is the only reading that does not turn a rate
control into a permanent penalty §7.3 provides no way to lift.

So no tier row is written and no new event name is invented. §9's
`autonomy.level.changed` is reserved for **persisted** changes —
promotion, and a manual tier change. A transient demotion is visible as
an `autonomy.decision.made` event carrying the lowered level and its
reason, plus a `cowork_audit` row.

## 26.4 `approval_requests` already existed

Phase 2a built it, one phase earlier than §18 planned, on the argument
that L1's draft hold and L2's approval hold are one mechanism. Phase 2b
therefore adds no table for it. Its link to the audit trail is
`correlation_id` rather than a foreign key, because one decision writes
several audit rows and "the" audit row does not exist.

## 26.5 L2 needed no new dispatch mechanism

In a chat-command control plane, §7.1's L1 ("drafts a reply, delivers it
to the owner. Nothing sent automatically") and L2 ("sends only after
explicit approval") are functionally the same: both produce a pending
decision the owner answers. Phase 2a covered both. §6.5's `/approve` and
`/reject` are therefore aliases of `/send` and `/drop`, added for the
documented vocabulary rather than as a second mechanism.

## 26.6 Settled parameters

- **Thread history in drafts:** the last 12 messages, truncated to 4000
  characters from the oldest end, never mid-message, passed as `user`
  turns. No summarization — that would be an extra model call on the
  safety path and an extra injection surface. `PromptInjectionGuard`
  sees the whole included history, not only the newest message, because
  the history is peer-written text and including it widens the injection
  surface from one message to twelve.
- **Recall:** `deleteMessage` first, `editMessageText` to a withdrawal
  notice as the fallback. The window deadline is checked server-side
  before the adapter is called, never left to fail at the vendor.
- **Autonomy quota:** counted from `channel_messages`, not a new table
  and not `backend/services/budget.py` — that guard is per-provider LLM
  cost, in memory, and resets on restart. Counting the thing being
  limited cannot drift from it.
- **`/digest`:** fully deterministic. A model summarizing counts can
  state them wrongly and persuasively; a digest that is always right is
  worth more than one that reads better.
- **Scope:** Phase 2b is smaller than 2a, since L2 and approvals already
  exist. It is not split.

## 26.7 A capability Phase 1 should not have declared

`TelegramBotAdapter` declared `EDIT_MESSAGE` and `DELETE_MESSAGE` in
Phase 1, and `IChannelAdapter` has no methods for either. That directly
contradicts the rule Phase 1 wrote in the same commit — a capability is a
promise the manager can keep today, not an inventory of what the vendor's
API could do. Phase 2b fixes it by adding the methods rather than by
withdrawing the claim.

---

# 27. Phase 2b Corrections

Continuing §23 and §25. Where **this document** is wrong, unimplementable
as written, or was contradicted by an earlier phase's own code.

## 27.1 §7.3 point 3's Undo cannot live in the digest

Point 3 says the owner "taps *Undo* in the digest". A digest is a
periodic summary; the recall window is ninety seconds. A recall the owner
learns about after it expired is not a recall, and no digest cadence
short enough to fix that would still be a digest.

So an autonomous send notifies the owner **immediately**, carrying the
text and the `/undo` instruction. The digest still reports the send
afterwards, which is what point 3 presumably wanted it for.

Related: `/undo` takes **no id**, though §7.3 writes "Undo <id>". Reading
an id off one message and typing it into another consumes most of a
ninety-second budget on a phone. Bare `/undo` withdraws the most recent
send still inside its window — unambiguous for a single owner in every
case that matters — and `/undo all` covers the case where two went out
while they were reading.

## 27.2 A quota demotion is transient, and §7.3 says so

Recorded in §26.3 as a decision; restated here as a correction because it
reads the opposite way at first glance. §7.3 point 5's "demotes the
surface to L2 automatically **until reset**" describes a state the next
decision recomputes, not a tier that is rewritten — and it is the only
reading that does not create a permanent penalty the document gives no
way to lift. No tier row is written, and `autonomy.level.changed` is
reserved for changes that persist.

## 27.3 Agreement is measured on verbatim sends, and the reason is narrow

§7.3 point 7 asks for "a measured agreement rate ≥ 90%" without defining
agreement. It is implemented as: the owner sent the draft **unchanged**.
An edit counts against, and so does a drop.

That is stricter than a similarity score would be, and it is the only
definition that matches what promotion buys — at L3 the draft goes out
verbatim with nobody reading it, so the question the number must answer
is "would you have sent exactly this?". A draft the owner had to fix is
one that would have gone out wrong. The similarity of each edit is
recorded anyway, because "changed one word forty times" and "rewrote it
forty times" are different problems and the rate cannot separate them.

Zero exchanges scores 0.0, not 1.0: an unmeasured peer must never look
like a perfect one.

## 27.4 Nothing started the shadow clock

`peer_tiers.shadow_until` was written by nothing, and
`shadow_complete()` is False whenever it is NULL. A peer the owner
whitelisted as Tier A could therefore never have become autonomous — a
safe failure, and still a broken mechanism. Starting the clock is now
part of seeding a Tier A row, and is a no-op on a peer that already has
one so a restart does not extend the period.

## 27.5 Phase 2a claimed a kill-switch layer it did not build

2a's commit message and `SECURITY.md` §6c both stated that the kill
switch halts at three layers, the third being "the agent checks again
immediately before it sends". The agent had no such check and no
reference to the zone at all. The worker's two checks — refuse to claim,
refuse to execute — leave a window where a task already mid-model-call
reaches the vendor after the switch is thrown.

Survivable while the only recipient was the owner's own chat. Not
survivable at L3, so the check exists from Phase 2b and is tested by
driving the agent directly against a killed zone.

## 27.6 L2 needed no dispatch of its own

Recorded in §26.5 and repeated here because §18's phase table implies
otherwise. In a chat control plane L1 and L2 are one mechanism with two
labels; `/approve` and `/reject` are aliases.

## 27.7 §7.3 point 8's disclosure is enforced by a guardrail §8 does not list

The footer is instructed to the model rather than appended after
generation, so it reads in the reply's own voice. That left nothing
checking that the model complied, which would have made disclosure
best-effort on the one path where it matters most.

``DisclosureGuard`` closes it, and it **mutates rather than blocks** —
§4.4 and §8 row 7 both allow a rewrite instead of a refusal. Refusing
would be the wrong trade twice: a good reply thrown away over a missing
line, and the owner losing a message rather than gaining a disclosure.

It runs **last** in the outbound chain, and the ordering is load-bearing
rather than tidy. Appending a constant to every reply before
``DuplicateGuard`` sees it makes two unrelated short messages
near-identical strings, and the duplicate check would begin blocking
legitimate replies. A guardrail breaking a guardrail is a failure worth
ordering around; there is a test that measures both similarity ratios so
the hazard cannot be re-introduced silently.

**Known limit.** Compliance is detected by looking for the configured
footer, normalized. A model that paraphrases the disclosure rather than
quoting it will not match, and the canonical footer is appended alongside
the paraphrase — the reply says the same thing twice. That is the safe
direction to be wrong in: the alternative is guessing whether an
arbitrary sentence counts as a disclosure, and guessing wrong there means
no disclosure at all.

§8's table has nine rows this system implements and no row for this one.
The guard is in §8's spirit and outside its list, recorded here rather
than quietly numbered into it.

## 27.8 The owner's chat is the control plane, and only that

§6.5 says "Telegram is also the control plane". Phase 2a and 2b treated
the owner's own chat as *both* the control plane and an ordinary
conversation the agent replies to. Those two readings are incompatible,
and the staged rollout found out how.

Commands are recorded in the thread before being intercepted — deliberate,
because an audit trail that cannot show the owner typing `/kill` is
missing the row that matters most. Phase 2b then began feeding thread
history into the draft prompt — also deliberate, because a draft without
context is a draft the owner edits for the wrong reasons.

Together they produced the first real draft generated from the owner's
chat:

> *"Salom! It looks like you might have pasted a list of commands by
> mistake."*

The model had read the help text answering an earlier `/start` as
something the owner had said, and answered it. Two correct decisions,
wrong in combination.

**From the rollout onward, a non-command message in the owner's thread is
observed and never drafted.** The owner's chat keeps everything it exists
for — commands, draft delivery, `/send` `/drop` `/undo` `/digest` — and
loses only being drafted *at*.

The cost is stated rather than hidden: the owner can no longer exercise
the peer path from their own chat, so verifying it needs a second
Telegram account. That verification was completed before the change, and
the evidence is in this section's history rather than in a test that can
no longer run.

## 27.9 `owner_chat_id` is per-installation, not committed

`SECURITY.md` §6b classifies it as an identifier rather than a secret,
and it belongs in configuration. It is nonetheless one person's Telegram
chat id, and a value committed to a repository is in that repository
permanently — so it is supplied through the
`JARVIS_TELEGRAM_OWNER_CHAT_ID` environment variable and the committed
default stays `None`.

That has a second effect worth more than the privacy one: **a fresh
checkout with no environment set opens only lock 1** and runs
observe-only. The safe configuration is the one in the repository, and
enabling the owner-facing half is a local act.

A blank value counts as unset, so `export JARVIS_TELEGRAM_OWNER_CHAT_ID=`
disables the owner-facing half rather than wiring an agent that delivers
into nowhere.

## 27.10 Nothing ran the shadow evaluator

`ShadowEvaluator` shipped in Phase 2b with a promotion gate, fixture
tests for both outcomes, and **no caller**. `agreement_rate` stayed NULL
and `sample_size` stayed zero, so `shadow_complete()` was permanently
False and a peer granted Tier A could never have been promoted — the
second time in this project that a correct mechanism was unreachable
because the one line that starts it was missing (§27.4 was the first).

It now runs after every approval decision. A decision is the only event
that changes the number, so a schedule would either lag it or spend
passes recomputing an unchanged answer, and the figure the owner reads is
current as of their last action rather than as of a background sweep they
cannot see.

**`/peers` is the monitoring surface.** It reports the two thresholds
separately rather than as one percentage, because they fail differently
and call for different responses: a low rate means the drafts are wrong,
a small sample means nothing is known yet, and one reads as "fix the
prompt" while the other reads as "wait".

## 27.11 The whitelist is per-installation too

`autonomy.peers` follows `owner_chat_id` (§27.9) out of the committed
configuration and into `JARVIS_TELEGRAM_PEERS`, formatted
`chat_id:TIER,chat_id:TIER`. A peer entry is somebody's Telegram chat id,
and a value committed to a repository stays in it.

It is still configuration in every sense §7.3 point 1 means — an explicit
grant that no code path creates — it simply arrives per-installation. And
it keeps lock 3 (`SECURITY.md` §6d) shut in the repository: a checkout
with no environment has an empty whitelist, every peer resolves to
UNKNOWN, and nothing can exceed L1.

A malformed entry is skipped with a warning rather than crashing startup,
but warned about loudly — a whitelist that silently lost a row would look
exactly like a whitelist that was working.

## 27.12 §6.5's control plane grew a second front door

§6.5 describes the control plane as typed commands, and §15 describes the
approval inbox as a panel in the desktop UI. Neither anticipated the
interaction that actually matters day to day: the owner, on a phone,
deciding on a draft in the ten seconds they have.

Phase 2c adds Telegram-native buttons and reply-to-edit **beside** the
typed commands, never instead of them. Both terminate in the same
`approve()` / `reject()`, so there is one place where an approval is
settled, one audit row, one shadow measurement, one idempotency
guarantee. The typed path's own tests pass unchanged, which is how that
claim is kept honest.

**What each door removes.** A tap removes typing a six-character code. A
reply removes it too — the id travels in Telegram's own
`reply_to_message_id`, so the owner types only the message. Neither
removes the code itself: it stays in small print on the card, in
`/status`, in `/digest` and in the audit trail, because it is what a
decision is found by afterwards.

**Why edit is a button that asks for typing.** Tapping "✏️ Tahrirlash"
decides nothing; it asks the owner to reply to that card. The value is
not avoiding the keyboard, it is avoiding having to name the draft
correctly while doing so.

**A decided card stays on screen and stays tappable.** The lookup is
scoped to undecided rows and `decide()` is already compare-and-set, so a
second tap — or a tap after the typed path settled it — reports a closed
decision rather than sending twice. A decision is terminal (§7.3), and
the new door does not get to reopen one.

**Authorization does not bend for a tap.** A callback from any chat other
than the owner's is refused before the payload is parsed, exactly as an
unauthorized typed command is (§14).

The L3 send notice gained an undo button carrying no id, for the reason
§27.1 gave for dropping the id from `/undo`: ninety seconds is not enough
time to read a command off one message and type it into another.

