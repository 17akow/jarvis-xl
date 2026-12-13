# 🗄 DATABASE.md

> **Status:** Production
> **Purpose:** Defines the complete data storage architecture for the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

J.A.R.V.I.S uses multiple storage systems because no single database is optimal for every type of data.

Each database has a dedicated responsibility.

Storage Components

- PostgreSQL
- Redis
- Qdrant
- Obsidian

Each storage engine is isolated behind the Database Manager.

---

# 2. Storage Architecture

```

Application

↓

Managers

↓

Database Manager

↓

┌────────────┬────────────┬────────────┬────────────┐
│ │ │ │
▼ ▼ ▼ ▼
PostgreSQL Redis Qdrant Obsidian

```

Applications never access storage directly.

---

# 3. Storage Responsibilities

| Storage | Purpose |
|----------|---------|
| PostgreSQL | Structured Data |
| Redis | Cache & Sessions |
| Qdrant | Vector Search |
| Obsidian | Knowledge Source |

---

# 4. PostgreSQL

Primary relational database.

Stores

- Users
- Sessions
- Tasks
- Conversations
- Settings
- Logs
- Workflow History

---

# 5. PostgreSQL Tables

Core tables

```

users

sessions

conversations

messages

tasks

workflows

settings

logs

agent_history

```

Every table should have

- UUID Primary Key
- created_at
- updated_at

---

# 6. Users

Stores user information.

Example

```

id

username

email

created_at

updated_at

```

---

# 7. Conversations

Stores chat sessions.

```

id

user_id

title

created_at

updated_at

```

---

# 8. Messages

Stores conversation history.

```

id

conversation_id

role

content

token_count

created_at

```

---

# 9. Tasks

Stores Planner tasks.

```

id

goal

status

priority

created_at

```

---

# 10. Workflow History

Stores workflow executions.

```

id

workflow_name

status

duration

created_at

```

---

# 11. Logs

Stores important runtime logs.

```

id

level

component

message

timestamp

```

---

# 12. Redis

Redis stores temporary data.

Uses

- Session Cache
- Prompt Cache
- Active Context
- Rate Limits
- Queues
- Temporary State

Redis should never become the permanent source of truth.

---

# 13. Redis Keys

Examples

```

session:{id}

context:{id}

cache:{hash}

workflow:{id}

rate_limit:{user}

```

---

# 14. Qdrant

Qdrant stores vector embeddings.

Stores

- Semantic Memory
- Knowledge Chunks
- Reflections
- Experiences

Qdrant never stores original markdown documents.

---

# 15. Collections

Examples

```

knowledge

memory

reflection

experience

documentation

```

---

# 16. Metadata

Each vector contains metadata.

Example

```

id

source

title

tags

created_at

document

chunk

```

Metadata improves semantic retrieval.

---

# 17. Database Manager

The Database Manager is the only component responsible for interacting with storage systems.

Responsibilities

- Route storage requests
- Validate data
- Select the appropriate storage engine
- Manage transactions
- Handle retries
- Normalize responses
- Monitor database health

Agents and Managers never communicate directly with PostgreSQL, Redis, or Qdrant.

---

# 17b. Cowork Zone Tables

Added by the Cowork Zone's Phase 0 skeleton (`COWORK_ZONE.md` §10). Four
coordination tables, owned entirely by `backend/managers/cowork/repositories/`
— nothing outside that package reads or writes them (`PROJECT_RULES.md` §13).

```
cowork_zones(id, name UNIQUE, status, kill_switch, paused_reason,
             quota_json, created_at, updated_at)

cowork_members(id, zone_id→, agent_name, capabilities, permission_scopes,
               enabled, created_at)
               UNIQUE(zone_id, agent_name)

cowork_tasks(id, zone_id→, type, status, priority, payload_json, dedupe_key,
             lease_owner, lease_expires_at, available_at, attempt_count,
             max_attempts, correlation_id, result_json, error_json,
             created_at, updated_at)
             UNIQUE(zone_id, dedupe_key) WHERE dedupe_key IS NOT NULL

surface_locks(surface_key PK, zone_id→, holder_agent, acquired_at, expires_at)
```

The remaining `COWORK_ZONE.md` §10 tables (`autonomy_policies`,
`content_items`,
`content_assets`, `publications`, `content_metrics`, `lead_records`)
belong to later rollout phases (§18 of that document) and are
deliberately not created yet — a table nothing can write to is schema
debt, not preparation. `channel_threads` and `channel_messages` left that
list in §17c, and `peer_tiers`, `guardrail_events`, `cowork_audit` and
`approval_requests` in §17d.

### Deviations from `COWORK_ZONE.md` §10, and why

**Engine.** §10 is titled "Data Model (PostgreSQL)" and §21.1 states
"State of record is Postgres". These tables are created in SQLite,
through the same append-only migration mechanism as every other table
here — the deliberate, already-recorded deviation described in §18 below
and in `backend/managers/database.py`. The SQL is written to stay
portable (no `RETURNING`, no `ON CONFLICT` clause, no advisory-lock
calls), so adopting PostgreSQL reimplements the Database Manager rather
than these repositories.

**`surface_locks` is a table, not a PostgreSQL advisory lock.**
`COWORK_ZONE.md` §5.3 says "advisory locks in Postgres" while §10 defines
this table with an `expires_at`. Those are different mechanisms:
advisory locks are session-scoped, carry no TTL, are invisible to
queries, and vanish on disconnect — so they cannot provide the
TTL-bounded, released-on-completion, restart-surviving behaviour §5.3
itself requires. The table can, and does so portably. `surface_key` as
the PRIMARY KEY is what makes "at most one holder" a schema guarantee
rather than an application convention.

**One column added to `cowork_tasks`.** `available_at`, the backoff
gate. §5.2 requires `failed → retry (backoff) → queued`, and with no
next-attempt timestamp a backed-off task returned to `queued` is
immediately claimable again — the backoff would do nothing at all.

**One column added to `cowork_zones`.** `paused_reason`, because
`ICoworkZone.pause(reason)` (§4.1) accepts a reason and §10 has nowhere
to keep it; without the column the reason is discarded the moment it is
given, and a restarted zone cannot say why it is paused.

**Type mappings.** SQLite has no array, boolean or timestamp types, so:
`capabilities` and `permission_scopes` (declared as arrays in §10) are
JSON arrays in TEXT; booleans are INTEGER 0/1, as `workflow_runs.attended`
already is; timestamps are ISO-8601 UTC TEXT, as every existing table
here uses.

**Dedupe is enforced by the database.** The partial UNIQUE index on
`(zone_id, dedupe_key)` is the guarantee behind §5.2's "re-delivered
webhooks collapse into the existing task". The repository additionally
performs its lookup and insert inside one transaction, so two concurrent
redeliveries cannot both find nothing and both insert; the index remains
as the schema-level backstop. The index is partial so that tasks with no
natural idempotency key do not all collide on NULL.

---

# 17c. Channel Layer Tables

Added by migration 6 (Cowork Zone Phase 1, `COWORK_ZONE.md` §18). Same
engine, same mechanism, same portability discipline as §17b. Owned by
`backend/managers/channels/repositories/`; nothing outside that package
reads or writes them.

```
channel_threads(id, zone_id→, channel, external_thread_id, peer_id,
                peer_display_name, peer_tier, state, last_inbound_at,
                last_outbound_at, memory_ref, created_at, updated_at)
                UNIQUE(channel, external_thread_id)

channel_messages(id, thread_id→, channel, direction, external_message_id,
                 body, media_json, idempotency_key, correlation_id,
                 created_at)
                 UNIQUE(channel, external_message_id)
                        WHERE external_message_id IS NOT NULL
                 UNIQUE(idempotency_key) WHERE idempotency_key IS NOT NULL
```

### Deviations from `COWORK_ZONE.md` §10, and why

**`channel` is denormalized onto `channel_messages`.** §10 declares
`UNIQUE(channel, external_message_id)` on that table, but `channel` lives
on `channel_threads` — and no engine can constrain uniqueness across a
join. The alternative was weakening the constraint to
`(thread_id, external_message_id)`, which would permit one vendor message
id to recur under two threads of the same channel: exactly the redelivery
case the constraint exists to stop. One column is cheaper than a hole in
the guarantee, and §10's constraint is now enforced as written.

**`body` replaces §10's `body_ref`.** A `_ref` implies a blob store to
point at, and this project has none, so the reference would point at
nothing. The rule `body_ref` serves is `COWORK_ZONE.md` §9's — message
bodies must not travel in event payloads — and that is honoured where it
actually applies: channel events and board task payloads carry ids, and
the body stays in this row.

**Six columns are absent.** §10 also lists `autonomy_level`,
`guardrail_json`, `model`, `provider`, `recallable_until` and
`recalled_at`. Each is written by machinery arriving in §18's Phase 2 or
later — autonomy policy, the guardrail chain, the AI Manager, the recall
window. Migration 5 declined to create tables nothing could write to; a
column nothing can write is the same debt at smaller scale, and
`ALTER TABLE ADD COLUMN` is portable when those phases land.

**Three columns are added to `channel_threads`.** `created_at` and
`updated_at`, consistent with every other table here and needed by the
UI's ordering; and `peer_display_name`, which normalization already
produces and the lane view needs so a thread reads as a person rather
than a numeric id.

**`external_message_id` is NULLABLE, and that is load-bearing.** Outbound
rows are inserted to reserve `idempotency_key` *before* the vendor is
called, and the id the vendor returns is written back after. Reserving
first is what makes concurrent duplicate sends impossible — the second
insert loses on the unique index — where a check-then-send would race in
exactly the window that produces a double-post. A reservation whose send
then fails is deleted rather than tombstoned, so a retry can take the key
again and the thread history never shows a message the peer did not
receive.

**Both unique indexes are partial**, for the same reason §17b's dedupe
index is: rows that legitimately carry no key must not all collide on
NULL. Inbound rows have no `idempotency_key`; not-yet-confirmed outbound
rows have no `external_message_id`.

**Idempotency is enforced by the database in both directions.** The
repositories additionally perform lookup and insert inside one
transaction, so two concurrent deliveries cannot both find nothing and
both insert; the indexes remain the schema-level backstop for any path
that ever bypasses the repository.

---

# 17d. Autonomy and Governance Tables

Added by migration 7 (Cowork Zone Phase 2a). Owned by
`backend/managers/cowork/repositories/`.

```
peer_tiers(id, zone_id→, channel, peer_id, tier, shadow_until,
           agreement_rate, sample_size, notes, created_at, updated_at)
           UNIQUE(zone_id, channel, peer_id)

guardrail_events(id, zone_id→, subject_type, subject_id, guardrail,
                 severity, passed, reason, created_at)

cowork_audit(id, zone_id→, actor_agent, action, autonomy_level,
             policy_json, guardrail_json, prompt_hash, model, provider,
             final_text, correlation_id, created_at,
             prev_hash, entry_hash)

approval_requests(id, zone_id→, short_id, subject_type, subject_id,
                  autonomy_level, draft_text, thread_id→, correlation_id,
                  requested_at, decided_at, decision, decided_by,
                  sent_text, channel_message_id)
                  UNIQUE(zone_id, short_id)
```

`autonomy_policies` remains deferred even though the policy service
ships in the same phase: §7.2's decision matrix is static configuration,
and nothing yet writes a policy row. The table is for runtime overrides —
quota demotion, per-peer exceptions — and arrives with the phase that
writes them.

### `cowork_audit` is append-only, and that is enforced

§10 writes "append-only" as a comment. No SQL schema can enforce it, so
two mechanisms do, the same two `backend/security/audit.py` uses:

1. **By construction.** `AuditRepository` exposes `record()` and reads.
   There is no update, no delete, no correction path. A wrong row is
   followed by another row.
2. **By hash chain.** Each row stores a keyed hash of its own canonical
   content plus the previous row's hash. Editing or deleting any row
   breaks every link after it, and `verify_chain()` reports the first
   break. The key lives in the OS keychain, so forging a re-verifying
   chain requires the key rather than the algorithm.

Reading the previous hash and inserting share one transaction. Without
that, two concurrent decisions could claim the same parent and fork the
chain — which verification would report as tampering that never happened.

**Four departures from §10's column list**, each because §7.3 point 9
requires something §10 has nowhere to put: `final_text` replaces
`payload_ref` (point 9 names "final text", and a `_ref` implies a store
that does not exist); `guardrail_json` is added (point 9 requires
guardrail results, §10 carries only `policy_json`); `prev_hash` and
`entry_hash` are the chain.

### `approval_requests` arrived a phase early

L1's "draft delivered to the owner, sent only if they say so" and L2's
"sent only after `/approve`" are one pending-decision mechanism; only the
policy verdict that created the row differs. A separate drafts table plus
a near-identical approvals table would be two names for one thing.

Two columns added: `draft_text`, because §10 assumes the subject row
holds the content and a draft has no other subject — and because nothing
about a pending decision may live in memory; and `short_id`, a
six-character handle, because the decision surface is a Telegram chat
where the owner types the id by hand. It excludes `0/O` and `1/I/L`, and
is unique per zone rather than globally so it stays short.

### `guardrail_events` and `cowork_audit.guardrail_json` are both right

The same checks are stored twice, and the duplication is deliberate
because the two answer different questions and only one of them is a
query:

- The audit blob answers *"what happened to this message"* — you hold a
  correlation id and want the whole decision in one row.
- The table answers *"how often does this guard fire"*, which is §13's
  named metric ("guardrail blocks by guardrail") and the basis of its
  block-rate-spike alert. Deriving that from JSON blobs across every
  audit row is not a query anyone runs twice.

So the blob is the record and the table is the index. Both are written
from one guardrail outcome in one pass, which is what keeps them from
disagreeing — and passing checks go into both, because a guard that was
disabled must not look like one that was satisfied.

### `peer_tiers` is never auto-created

§7.3 point 1: "L3 requires an explicit `peer_tier = A` row. There is no
default to autonomous." That is only true if the absence of a row stays
absent, so the repository has no lookup-or-create path — `get()` returns
`None` and the policy decides what `None` means (the unknown-peer level).
`seed()` is the one insert path, called at startup from configuration,
and it never overwrites: the tier is the owner's to grant, and
`agreement_rate` / `sample_size` / `shadow_until` are the evaluator's to
measure. A restart that reset measured history would make shadow mode
unfinishable.

---

# 17e. The Recall Window Columns

Added by migration 8 (Cowork Zone Phase 2b) — the two columns migration 6
deferred with exactly this phase in mind, arriving by
`ALTER TABLE ADD COLUMN` as that note predicted.

```
channel_messages  + recallable_until TEXT
                  + recalled_at      TEXT
```

**Three states, kept distinguishable.** NULL `recallable_until` means the
message was never recallable — it was not an autonomous send. A deadline
in the past means the window closed. A set `recalled_at` means it was
already withdrawn. These are three different answers to an owner asking
"can I take that back", and collapsing them would make "you are too late"
indistinguishable from "there was never anything to undo" at the moment
that distinction matters most.

**The deadline is enforced in application code, before the vendor is
called.** Telegram lets a bot delete its own message for 48 hours;
`COWORK_ZONE.md` §7.3 point 3 configures 90 seconds. Leaving the check to
the API would silently make the real window the vendor's, not the one the
owner chose.

The partial index covers the `/undo` lookup — what is still inside its
window, newest first — and is partial because only autonomous sends
carry a deadline at all.

---

# 18. Database Selection Rules

Every type of data has a designated storage location.

| Data Type | Storage |
|------------|----------|
| User Data | PostgreSQL |
| Conversations | PostgreSQL |
| Tasks | PostgreSQL |
| Workflow History | PostgreSQL |
| Application Settings | PostgreSQL |
| Session Cache | Redis |
| Temporary Context | Redis |
| Prompt Cache | Redis |
| Semantic Memory | Qdrant |
| Knowledge Embeddings | Qdrant |
| Reflection Memory | Qdrant |
| Markdown Documents | Obsidian |
| Cowork zones, members, board tasks | PostgreSQL (see note) |
| Surface locks | PostgreSQL (see note) |
| Channel threads and messages | PostgreSQL (see note) |
| Peer tiers, approvals, guardrail events | PostgreSQL (see note) |
| Autonomy audit trail | PostgreSQL (see note) |

Choosing the wrong storage backend is considered an architectural violation.

**Recorded deviation (Phase 3 onward).** The implementation runs SQLite
behind the Database Manager rather than PostgreSQL, for a single-user,
local-first deployment with no server or Docker dependency. The rule this
table exists to protect — that the engine is isolated behind one
component — is honoured: `backend/managers/database.py` is the only file
permitted to import a storage driver, enforced at the import level by
`tests/unit/test_database_boundary.py`. The Cowork Zone tables (§17b) and
the channel layer tables (§17c) and the governance tables (§17d) follow
the same deviation and keep their SQL portable.

---

# 19. Relationships

PostgreSQL maintains relational integrity.

```
User
 │
 ├──────────────┐
 ▼              ▼
Conversation   Settings
 │
 ▼
Messages
 │
 ▼
Tasks
 │
 ▼
Workflow History
```

Foreign keys must enforce consistency.

---

# 20. Transactions

Critical write operations must use database transactions.

Transactional operations include

- User creation
- Workflow creation
- Task updates
- Settings changes
- Memory synchronization

Transactions should be atomic.

Either all changes succeed or none are applied.

---

# 21. Indexing Strategy

Indexes should exist on frequently queried columns.

Examples

- user_id
- conversation_id
- created_at
- updated_at
- workflow_status
- task_status

Avoid unnecessary indexes that slow write performance.

---

# 22. Caching Strategy

Redis is the first layer before persistent storage.

```
Application

↓

Redis

↓

PostgreSQL
```

Frequently accessed data should be cached.

Examples

- Active sessions
- User preferences
- Context windows
- Prompt templates

Cache invalidation must occur after updates.

---

# 23. Knowledge Storage

Knowledge documents are never stored inside PostgreSQL.

Knowledge pipeline

```
Markdown

↓

Obsidian

↓

Parser

↓

Chunk Engine

↓

Embedding Generator

↓

Qdrant
```

Obsidian remains the canonical source.

Qdrant stores only searchable vectors.

---

# 24. Data Lifecycle

Every record follows a lifecycle.

```
Create

↓

Validate

↓

Store

↓

Read

↓

Update

↓

Archive

↓

Delete
```

Deletion should be avoided unless required.

Archiving is preferred.

---

# 25. Backup Strategy

Regular backups are mandatory.

Backup Targets

- PostgreSQL
- Redis snapshots
- Obsidian Vault
- Qdrant collections
- Configuration files

Recommended Schedule

- Hourly snapshots (Redis)
- Daily database backup
- Weekly full backup
- Monthly archive

Backups should be encrypted and verified.

---

# 26. Migration Strategy

Database schema changes must use migrations.

Rules

- Version controlled
- Reversible
- Tested before deployment
- Never modify production manually

Every migration should include rollback support.

---

# 27. Retention Policy

Different data types have different retention periods.

Examples

| Data | Policy |
|------|--------|
| Conversations | Permanent |
| Logs | 90 Days |
| Cache | Automatic Expiration |
| Workflow Queue | Until Completion |
| Temporary Context | Session Lifetime |

Retention policies should be configurable.

---

# 28. Performance Optimization

Performance strategies include

- Connection pooling
- Prepared statements
- Batch inserts
- Query optimization
- Lazy loading
- Pagination
- Redis caching
- Parallel retrieval

Database performance should be monitored continuously.

---

# 29. Security

All storage systems must follow strict security rules.

Requirements

- Encrypt sensitive data at rest
- Encrypt traffic in transit
- Principle of least privilege
- Database authentication
- Audit logging
- Regular backups
- Secret management

Secrets must never be stored inside source code.

---

# 30. Monitoring

The Database Manager continuously monitors storage systems.

Metrics

- Query latency
- Connection count
- Cache hit ratio
- Storage usage
- Slow queries
- Replication status
- Backup status

Threshold violations should generate alerts.

---

# 31. Failure Recovery

When storage becomes unavailable

```
Failure

↓

Detection

↓

Retry

↓

Fallback (if available)

↓

Log

↓

Alert

↓

Recover
```

The application should degrade gracefully whenever possible.

---

# 32. Future Expansion

The storage architecture supports future technologies.

Possible additions

- Object Storage
- Cloud SQL
- Distributed PostgreSQL
- Vector Replication
- Multi-region Storage
- Data Warehouse
- Time-Series Database

Future databases should integrate through the Database Manager.

---

# 33. Design Rules

Mandatory rules

- Never bypass the Database Manager.
- Never store embeddings in PostgreSQL.
- Never store Markdown documents in Qdrant.
- Never use Redis as permanent storage.
- Every schema change requires a migration.
- Every write operation must be validated.
- Every critical operation must be logged.
- Every backup must be tested.

---

# 34. Summary

The database architecture of J.A.R.V.I.S is built around specialized storage engines, each optimized for a specific type of data.

Core principles include:

- PostgreSQL for structured data
- Redis for caching and temporary state
- Qdrant for semantic vector search
- Obsidian as the canonical knowledge source
- Centralized access through the Database Manager
- Secure, scalable, and maintainable storage practices

This design ensures that each storage technology is used for its intended purpose while preserving data integrity, performance, and long-term scalability.