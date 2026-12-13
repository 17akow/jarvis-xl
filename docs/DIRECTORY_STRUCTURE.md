# 📂 DIRECTORY_STRUCTURE.md

> **Status:** Production
> **Purpose:** Defines the official directory layout, ownership rules, and placement conventions for every file in the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

A consistent directory structure improves

- Discoverability
- Maintainability
- Scalability
- Team collaboration
- Code ownership

Every file has a clearly defined location.

---

# 2. Root Structure

```
jarvis/

├── backend/
├── frontend/
├── docs/
├── tests/
├── knowledge/
├── workflows/
├── docker/
├── config/
├── scripts/
├── assets/
├── logs/
├── backups/
├── .github/
├── .env.example
├── docker-compose.yml
├── pyproject.toml
├── package.json
└── README.md
```

---

# 3. Backend Structure

```
backend/

├── api/
├── agents/
├── managers/
├── services/
├── tools/
├── workflows/
├── memory/
├── knowledge/
├── models/
├── providers/
├── events/
├── security/
├── storage/
├── config/
├── core/
├── utils/
└── main.py
```

Each directory has a single responsibility.

---

# 4. Frontend Structure

```
frontend/

├── src/
│
├── components/
├── pages/
├── hooks/
├── contexts/
├── layouts/
├── services/
├── api/
├── store/
├── assets/
├── styles/
├── utils/
└── types/
```

The frontend follows a feature-oriented organization.

---

# 4b. Cowork Zone Placement

Added by the Cowork Zone skeleton (`COWORK_ZONE.md` §19).

```
backend/managers/cowork/
├── __init__.py
├── models.py            # package import surface + retry policy
├── zone_board.py        # task state machine, leases, dedupe, retry
├── surface_lock.py      # TTL-bounded advisory locks
├── cowork_manager.py    # the ICoworkZone implementation
├── worker.py            # ZoneWorker loop + EchoAgent test double
└── repositories/        # zones, tasks, locks, peer tiers, audit,
                         # approvals, guardrail events

backend/managers/channels/          # added by Phase 1
├── __init__.py
├── models.py            # package import surface + ChannelThread
├── channel_manager.py   # resolution, normalization, idempotency, pacing
├── rate_limit.py        # the outbound token bucket
├── adapters/
│   ├── telegram_bot_adapter.py     # real Bot API transport
│   └── fake_channel_adapter.py     # the fake every adapter ships (§17)
└── repositories/        # channel_threads, channel_messages

backend/services/
├── channel_inbound.py   # ChannelInboundService + TelegramPollingLoop
├── control_commands.py  # the deterministic command grammar (Phase 2a)
├── autonomy/            # policy.py (2a) + shadow.py (2b)
└── guardrails/          # the ordered fail-closed pipeline (Phase 2a)
    ├── service.py
    ├── text_guards.py   # the six that are pure functions of a string
    └── history_guards.py # the two defined over what was already sent

backend/agents/
└── telegram_agent.py    # the first agent that decides what to say

backend/security/
└── credentials.py       # ICredentialResolver implementations

backend/events/
├── bus.py               # InProcessEventBus (IEventBus)
└── types.py             # cowork + channel event catalogue, event factory

frontend/src/pages/CoworkZone/
├── CoworkZone.tsx       # the read-only panel
├── AgentLanes.tsx
├── ZoneBoard.tsx
├── EventTimeline.tsx
└── useCoworkZone.ts
```

`backend/agents/social/` (also named in §19) belongs to later rollout
phases and does not exist yet: it holds the two Instagram agents, and
`TelegramAgent` — the one Phase 2a builds — lives directly under
`backend/agents/` beside the existing orchestrator rather than in a
social/ subpackage it would be the only Telegram member of. `ManychatInstagramAdapter` is likewise absent from `adapters/`
— it waits for Phase 3 and a real Instagram Business account.

**Two test doubles ship in `backend/`, not `tests/`.** `EchoAgent` and
`ObserverAgent` live in `worker.py`, and `FakeChannelAdapter` in
`adapters/`. `COWORK_ZONE.md` §17 says every adapter *ships* a fake,
which reads as alongside; a fake under `tests/` is also unavailable for a
credential-free local run of a zone.

**The channel-to-board join is a service, not a manager method.**
`COWORK_ZONE.md` §6.5 draws `channel.message.received` →
`CoworkManager.submit_task`. Putting that in either manager would make
them mutually dependent, or put channel knowledge in the component §21.2
insists does no domain reasoning, so it lives in
`backend/services/channel_inbound.py` — which is what `SYSTEM_DESIGN.md`
§18 says a service is for.

**Contract types are not in the manager package.** `ICoworkZone`,
`IAutonomyPolicy`, `IGuardrail` and every DTO in their signatures live in
`backend/core/interfaces.py`, with every other contract. §14's dependency
direction is Managers → Interfaces, so a DTO appearing in an interface
signature cannot be defined under a manager without inverting it.
`backend/managers/cowork/models.py` re-exports them as the package's
single import surface.

**The frontend panel is under `src/`.** §4 lists `pages/` as a top-level
frontend directory; every real module in this project lives under
`frontend/src/`, so the panel follows the code rather than the diagram.

---

# 5. Documentation

```
docs/

ARCHITECTURE.md

SYSTEM_DESIGN.md

AGENTS.md

TOOLS.md

...

README.md
```

Architecture documentation is stored only here.

---

# 6. Knowledge

```
knowledge/

├── notes/
├── projects/
├── documentation/
├── research/
├── prompts/
└── templates/
```

Obsidian manages this directory.

---

# 7. Tests

```
tests/

├── unit/
├── integration/
├── e2e/
├── performance/
├── security/
└── fixtures/
```

Test code mirrors production structure whenever practical.

---

# 8. Workflows

```
workflows/

├── templates/
├── exports/
├── schemas/
└── examples/
```

Workflow definitions remain version-controlled.

---

# 9. Configuration

```
config/

├── app.py
├── ai.py
├── database.py
├── workflow.py
├── logging.py
└── security.py
```

Configuration files never contain secrets.

---

# 10. Assets

```
assets/

├── icons/
├── images/
├── sounds/
├── fonts/
└── animations/
```

Static resources remain separate from source code.

---

# 11. Logs

```
logs/

├── application/
├── audit/
├── workflow/
├── security/
└── performance/
```

Logs are generated automatically and should not be committed to version control.

---

# 12. Scripts

```
scripts/

├── setup/
├── migration/
├── deployment/
├── maintenance/
└── utilities/
```

Scripts automate repetitive operational tasks.

---

# 13. Ownership Rules

Each directory has a clearly defined owner.

Examples

- `agents/` → Agent Layer
- `managers/` → Coordination Layer
- `providers/` → External integrations
- `tools/` → Tool implementations
- `events/` → Event System

Responsibilities should never overlap.

---

# 14. Import Rules

Allowed dependency direction

```
API

↓

Managers

↓

Services

↓

Interfaces

↓

Providers

↓

Infrastructure
```

Reverse dependencies are prohibited.

---

# 15. Design Rules

Mandatory rules

- Every directory has a single responsibility.
- Infrastructure never depends on business logic.
- Documentation remains inside `docs/`.
- Tests remain outside production code.
- Secrets never exist inside repository files.
- Generated files remain outside source directories.

---

# 16. Summary

The Directory Structure defines the official physical organization of the J.A.R.V.I.S AI Operating System.

By enforcing consistent placement rules, dependency direction, and ownership boundaries, the project remains organized, scalable, and maintainable as it grows.