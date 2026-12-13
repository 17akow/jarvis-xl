# 📝 CHANGELOG.md

> **Status:** Living Document
> **Purpose:** Records all notable changes made to the J.A.R.V.I.S AI Operating System.

---

# Changelog

All notable changes to this project are documented in this file.

The format is inspired by **Keep a Changelog** and follows **Semantic Versioning (SemVer)**.

---

# Versioning Policy

Format

```
MAJOR.MINOR.PATCH
```

Example

```
1.0.0
```

Where

- MAJOR → Breaking architectural changes
- MINOR → New features
- PATCH → Bug fixes and minor improvements

---

# Categories

Each release documents changes under the following sections.

- Added
- Changed
- Improved
- Fixed
- Removed
- Deprecated
- Security

---

# [Unreleased]

## Added

- **Cowork Zone — Phase 0 skeleton** (`COWORK_ZONE.md` §18). The
  coordination layer for long-running, externally-triggered agent work,
  with zero external integrations: no channel, no LLM call, no n8n.
  - `CoworkManager` implementing `ICoworkZone` (§4.1) — zone lifecycle,
    membership, backpressure, and zone-level events.
  - Zone Board (`zone_board.py`): the §5.2 task state machine as an
    explicit transition table, with leases, heartbeats, `dedupe_key`
    collapsing, attempt counting, and exponential backoff on retry.
  - TTL-bounded surface locks (§5.3) returning `SurfaceBusy` rather than
    blocking.
  - `ZoneWorker` — the §12 claim/heartbeat/execute/complete loop with a
    bounded semaphore — plus the `EchoAgent` test double that makes the
    loop exercisable end to end with no external dependency.
  - Migration 5: `cowork_zones`, `cowork_members`, `cowork_tasks`,
    `surface_locks`, including §10's `UNIQUE(zone_id, dedupe_key)`.
  - `config/cowork.py` (§16), validated at startup, no secrets.
  - Read-only API (`GET /api/v1/cowork/zones`, `.../status`,
    `.../tasks`) and a `/ws/cowork` event stream.
  - Read-only React panel at `frontend/src/pages/CoworkZone/`: agent
    lanes, live board, and an event timeline with correlation-ID
    drill-down.
- **Event Bus** (`backend/events/`) — `IEventBus` and an in-process
  implementation, specified in `EVENT_SYSTEM.md` since Milestone 1 and
  implemented now because the Cowork Zone is its first publisher.
  Enforces event immutability, idempotency by event ID, and
  per-subscriber failure isolation.
- **`Result[T]` / `ErrorResult`** (`backend/core/result.py`) — the error
  contract `INTERFACES.md` §19 has specified from the start, used by the
  Cowork Zone interfaces.
- `IAutonomyPolicy` and `IGuardrail` as interfaces only (§4.3, §4.4);
  no implementations in this phase.
- **Cowork Zone — Phase 1 channel layer** (`COWORK_ZONE.md` §18). One
  governed path for messages in and out, with zero AI and zero autonomy:
  nothing yet decides what to say.
  - `IChannelAdapter` (§4.2) and its DTOs, minus `publish_media()` —
    content publishing is Phase 4's `GraphApiPublishAdapter`.
  - `ChannelManager` — adapter resolution, inbound normalization,
    idempotency in both directions, and outbound rate limiting. No LLM
    call, no autonomy decision, and no knowledge of the board.
  - `TelegramBotAdapter` — real Bot API transport over `getUpdates` long
    polling (§23.3 records why not a webhook), declaring only the
    capabilities the send path can honour.
  - `FakeChannelAdapter` — the fake §17 requires every adapter to ship.
  - A token-bucket limiter (§12): bursts queue, nothing is dropped.
  - `ICredentialResolver` and a keychain-backed implementation, so an
    adapter receives a credential instead of importing the secret store
    (§14, `SECURITY.md` §6b). Storage is unchanged; no `.env` path added.
  - Migration 6: `channel_threads`, `channel_messages`, with §10's
    uniqueness constraints enforced by the database in both directions.
  - `ObserverAgent` and `ChannelInboundService` — an inbound message
    becomes a board task and completes, proving the pipe without
    inventing autonomy ahead of schedule.
  - `channel.*` events (§9), `GET /api/v1/cowork/channels`, and a typed
    `channels` configuration section.
  - One live test against the real Telegram Bot API, skipped unless a bot
    token resolves from the OS keychain.
- **Cowork Zone — Phase 2a: Telegram, governed** (`COWORK_ZONE.md` §18,
  §24). The first LLM call in Cowork and the first draft written in the
  owner's name — with nothing reaching a peer unattended.
  - `AutonomyPolicyService` implementing `IAutonomyPolicy` (§3.4, §4.3):
    §7.2's decision matrix plus §7.3's envelope, deterministic, no
    provider anywhere in it. Nothing in it can raise a level.
  - `GuardrailService` and eight of §8's ten guards, ordered and
    fail-closed at the runner rather than in each guard.
  - `peer_tiers` with no auto-creation path (§7.3 point 1), and a shadow
    gate that caps a configured Tier A at L1 until promotion is earned.
  - `TelegramAgent` (registered in `AGENTS.md` §27b) at L0 and L1:
    inbound guardrails, draft, outbound guardrails, policy, deliver to
    the owner.
  - `cowork_audit`, append-only by construction and hash-chained against
    edits, recording refusals as well as sends.
  - `approval_requests` as durable pending state, with `/send <id>`,
    `/send <id> <text>` and `/drop <id>`.
  - The kill switch (§7.3 point 6), halting at claim, execute and send,
    and surviving a restart.
  - A deterministic command grammar authorized against `owner_chat_id`
    before parsing, with no model in the path.
  - Governance events (§9), typed `autonomy` and `guardrails`
    configuration, and migration 7.
  - **Known gap, closed in Phase 2b:** drafts were generated from the
    single inbound message. Thread history landed first in 2b, before
    the shadow harness, for the reason §25.8 gave.
- **Cowork Zone — Phase 2b: L3, recall and earned promotion**
  (`COWORK_ZONE.md` §18, §24). The first path that puts a message in
  front of another person with nobody reading it first.
  - Thread history in the draft prompt: twelve messages, four thousand
    characters, dropped from the oldest end, with the injection guard
    reading the whole of it.
  - `edit_message` / `delete_message` on `IChannelAdapter` — the
    capabilities Phase 1 declared without implementing (§26.7).
  - The recall window (§7.3 point 3): migration 8's two columns,
    `/undo`, and a deadline enforced in application code rather than left
    to the vendor's 48-hour limit.
  - L3 dispatch, with the kill switch checked immediately before the
    send and the owner notified in time to use the window.
  - All three of §7.3 point 5's quota caps, counted from
    `channel_messages` so a restart cannot reset them.
  - `ShadowEvaluator` and the promotion gate: verbatim-only agreement,
    both thresholds, and the shadow clock that nothing previously
    started (§27.4).
  - `/digest`, deterministic and model-free; `/approve` and `/reject` as
    §6.5's aliases.
  - `autonomy.level.changed` and `message.recalled` complete §9's
    Governance category.
  - **Phase 2c — control-plane UX.** Inline buttons on every draft card
    (send / edit / drop) and reply-to-edit, both terminating in the same
    `approve()`/`reject()` the typed commands use — a second front door,
    not a second implementation (`COWORK_ZONE.md` §27.12). Cards lead
    with the peer's name and quote the message being answered; `/status`
    names the peer beside each waiting draft; the L3 send notice gained
    an undo button. `IChannelAdapter` gained `normalize_callback` and
    `answer_callback`, `SendRequest` gained `buttons`, `InboundMessage`
    gained `reply_to_message_id`, and migration 9 added
    `approval_requests.card_message_id`.
  - `DisclosureGuard` — a guardrail §8's table does not list, enforcing
    §7.3 point 8. It mutates rather than blocks and runs last, because a
    constant appended before `DuplicateGuard` makes unrelated short
    replies look identical (§27.7).

## Changed

- `DatabaseManager._Transaction` gained `fetch_one` / `fetch_all`, so a
  caller can read and write atomically inside one transaction. Dedupe
  collapsing and surface-lock acquisition both need look-decide-write to
  be indivisible; without transactional reads each degrades into a
  check-then-act race.
- The HUD status bar and `App.tsx` view toggle gained a third view for
  the Cowork Zone panel (no routing dependency added).
- `/ws/cowork` now subscribes to `cowork.*` **and** `channel.*`. The bus
  matches a single trailing `*` and these are sibling roots, so one
  pattern could not carry both — channel events would never have reached
  the UI timeline.
- `ManychatInstagramAdapter` moved from Phase 1 to Phase 3. Its payload
  shapes were specified by reference to `Agent1_Agent2_Architecture.md`,
  which has never existed in this repository (`COWORK_ZONE.md` §23.1).
- `COWORK_ZONE.md` gained §23, recording where that document is wrong or
  has been overtaken: the missing reference document, the OS keychain
  rather than environment variables, long polling rather than a webhook,
  and the four places §4.2/§10 could not be implemented as written. §24
  and §25 continue it for Phase 2a — most importantly that there is no AI
  Manager in this codebase, and that shadow mode measures the owner's
  edit rather than a reply the Bot API cannot observe.
- **`claim_task` now filters by task type.** §21.2 describes an ownership
  table that was never built, so the first idle worker claimed any task.
  Harmless while the two agents were interchangeable stand-ins; with a
  real `TelegramAgent` it would have had the observer claim reply tasks
  and complete them by logging.
- `LLMResponse` gained `model` and `provider`, defaulted. §7.3 point 9
  requires both in an audit row and no caller could learn either.
- `ICoworkZone` gained `kill(reason)`, which §4.1's method set omits
  while §7.3 point 6 requires the behaviour.
- `IGuardrail.check` takes a `GuardrailCandidate` rather than a string,
  and guards declare which direction they read.
- `TaskResult` gained `awaiting_human`; a draft waiting on the owner now
  shows as `escalated` on the board rather than `completed` (§26.2).
- `ChannelManager.send_message` takes `recall_seconds`, defaulting to
  zero — a draft the owner approved is not recallable, because they read
  it.
- **`COWORK_ZONE.md` gained §26 and §27.** §27.5 records a claim Phase 2a
  made and did not implement: the kill switch's third layer, checked by
  the agent immediately before a send, did not exist. Harmless while the
  only recipient was the owner's own chat; not harmless at L3.

## Improved

-

## Fixed

-

## Removed

-

## Deprecated

-

## Security

- Channel events and board task payloads carry ids only, never message
  text. Inbound text is a peer's private message and attacker-controllable
  data, and the event stream reaches every open browser tab.
- `ResolvedCredential` suppresses its generated `repr`, so a credential
  cannot print itself from a traceback or a debugger frame. This sits
  behind the existing log-redaction set rather than replacing it.
- `TelegramBotAdapter` never interpolates an exception's text or a
  response URL into an error it returns. The Bot API puts the token in
  the URL path and `httpx` includes request URLs in several of its
  exception messages.
- Inbound guardrails run before the model is called, not after. A guard
  that ran afterwards would already have paid for the injection.
- `SecretLeakGuard` does not quote the matched value into its reason, and
  the notice telling the owner a reply was withheld does not carry the
  draft — that path fires for exactly the failures where forwarding the
  text would leak it into a second thread.
- Button taps are authorized against the owner's chat id before the
  payload is parsed, exactly as typed commands are — §14 does not bend
  because the input arrived as a tap. A tap on an already-decided card is
  a no-op that says so, not a second send.
- Callback payloads carry a short opaque verb and a short id, never text.
  Telegram caps them at 64 bytes, and a payload able to carry a message
  body would be a route for content to re-enter the system without a
  guardrail pass.
- Control commands are authorized against the owner's chat id *before*
  parsing. A stranger's `/kill` is not a command that fails
  authorization, it is not a command — treating it as one would leak that
  the command exists and would run attacker-controlled text through the
  parser.
- Disclosure of assistant involvement (§7.3 point 8) is on by default for
  every tier, Tier A included. It is instructed to the model so it reads
  in the reply's own voice, and `DisclosureGuard` appends it when the
  model did not — enforced rather than best-effort.
- The kill switch is now checked by the agent immediately before an
  autonomous send, closing the window where a task already mid-model-call
  reaches the vendor after the switch is thrown.
- The recall deadline is enforced before the adapter is called. Telegram
  would permit the deletion for 48 hours; the configured window is 90
  seconds, and leaving the check to the API would silently make the
  safety window two days long.
- Thread history widened the prompt's injection surface from one message
  to twelve, so `PromptInjectionGuard` now reads the whole included
  history joined into one string — catching an instruction planted an
  earlier message, or split across two.

---

# [1.0.0] - Initial Architecture Release

## Added

- Desktop architecture based on Tauri
- React frontend
- FastAPI backend
- LangGraph agent orchestration
- Multi-provider AI architecture
- Planner Agent
- Agent Orchestrator
- Workflow Engine
- Context Engine
- Memory System
- Knowledge System
- Event Bus
- Tool Manager
- Configuration Manager
- Logging Manager
- Security framework
- Provider abstraction layer

---

## Documentation

Added production documentation

- README
- ARCHITECTURE
- SYSTEM_DESIGN
- AGENTS
- TOOLS
- DATABASE
- MEMORY
- KNOWLEDGE_SYSTEM
- CONTEXT_ENGINE
- WORKFLOW_ENGINE
- MODEL_PROVIDER
- API_SPECIFICATION
- SECURITY
- CONFIGURATION
- EVENT_SYSTEM
- INTERFACES
- ERROR_HANDLING
- LOGGING
- TESTING
- CODING_STANDARDS
- PROMPTING_GUIDE
- SELF_IMPROVEMENT
- TECH_STACK
- DEPLOYMENT
- DIRECTORY_STRUCTURE
- ROADMAP
- CONTRIBUTING

---

## Infrastructure

Added

- PostgreSQL
- Redis
- Qdrant
- Docker
- Docker Compose

---

## Knowledge

Added

- Obsidian integration
- Markdown parsing
- Semantic indexing
- Vector retrieval

---

## AI

Added

Support for

- Gemini
- OpenAI
- Anthropic
- Ollama

---

## Automation

Added

- n8n execution layer
- Workflow abstraction
- Execution Adapter

---

## Security

Added

- Authentication framework
- Authorization model
- Secret management
- Structured audit logging

---

## Testing

Added

- Unit testing strategy
- Integration testing strategy
- End-to-end testing strategy
- Performance testing plan

---

# Release Template

```
# [x.y.z] - YYYY-MM-DD

## Added

-

## Changed

-

## Improved

-

## Fixed

-

## Removed

-

## Deprecated

-

## Security

-
```

---

# Release Rules

Every release must

- Update version number
- Update release date
- Document all architectural changes
- Document breaking changes
- Include migration notes if necessary

---

# Breaking Changes

Breaking changes require

- Major version increment
- Migration guide
- Documentation updates
- API documentation updates

Breaking changes should be minimized.

---

# Migration Notes

If a release requires migration

Document

- Configuration changes
- Database migrations
- API changes
- Workflow changes
- Compatibility considerations

Migration instructions should be clear and reproducible.

---

# Deprecation Policy

Deprecated features

- Remain documented
- Continue functioning for at least one major release (where practical)
- Include recommended replacements
- Include planned removal version

Deprecated functionality should not receive new features.

---

# Security Releases

Security releases should include

- Vulnerability summary
- Severity
- Affected components
- Mitigation steps
- Upgrade recommendation

Sensitive exploit details should not be disclosed until appropriate.

---

# Documentation Requirements

Every release should update

- README (if applicable)
- API documentation
- Architecture documentation (if affected)
- Configuration documentation
- Migration guide (if required)

Documentation is part of the release.

---

# Design Rules

Mandatory rules

- Every release updates this changelog.
- Breaking changes require a major version increment.
- Every architectural change must be documented.
- Security fixes must be clearly identified.
- Releases should follow Semantic Versioning.
- Migration guidance is required for incompatible changes.

---

# Summary

The Changelog provides a complete historical record of the evolution of the J.A.R.V.I.S AI Operating System.

By documenting every significant change, following Semantic Versioning, and recording migration guidance, the project remains transparent, maintainable, and predictable for both developers and users.