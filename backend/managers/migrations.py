"""Schema migrations — explicit, ordered, versioned SQL (Phase 3).

A deliberately tiny mechanism (PROJECT_RULES §21 "add infrastructure only
when needed", DATABASE.md §26 "every schema change requires a migration"):
an ordered list of ``Migration(version, name, statements)`` plus a
``schema_migrations`` bookkeeping table. No ORM, no Alembic — the whole
migration surface is this file, applied by ``DatabaseManager.initialize()``.

Rules this encodes:
  - Migrations are applied in ascending ``version`` order.
  - Each is recorded in ``schema_migrations`` inside the SAME transaction
    that applies it, so applying is all-or-nothing and re-running is a
    no-op (idempotent — a version already recorded is skipped).
  - Migrations are append-only and immutable once shipped: to change the
    schema you add a new version, never edit an old one (editing a shipped
    migration would desync deployed databases from the code).

Table shapes follow DATABASE.md §5-8 (sessions/conversations/messages,
UUID PK + created_at/updated_at) and §19 (foreign keys enforce
consistency). The ``facts`` table is Phase 3's own addition — fact memory
with mandatory provenance and non-destructive conflict versioning
(MEMORY.md §1/§3); every provenance column is ``NOT NULL`` so a fact
without provenance is rejected by the schema itself, not just by code.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Migration:
    """One schema version: a name and the statements that define it. Each
    statement is executed in order, then the version is recorded — all in a
    single transaction (see ``DatabaseManager._apply_migration``).
    """

    version: int
    name: str
    statements: tuple[str, ...]


# ---------------------------------------------------------------------------
# THE migrations. Append new versions to the END; never edit a shipped one.
# ---------------------------------------------------------------------------
MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="conversation_and_fact_memory",
        statements=(
            # Durable sessions — a session outlives any single WebSocket
            # connection (Phase 3 pays 2A2's flagged session/connection/
            # correlation-id conflation debt).
            """
            CREATE TABLE sessions (
                id          TEXT PRIMARY KEY,
                title       TEXT,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """,
            # One conversation thread per session for now (DATABASE.md §7).
            # Kept as its own table so multiple conversations per session can
            # arrive later without a migration of the message table.
            """
            CREATE TABLE conversations (
                id          TEXT PRIMARY KEY,
                session_id  TEXT NOT NULL REFERENCES sessions(id),
                title       TEXT,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """,
            # The raw conversation record (DATABASE.md §8): every user/
            # assistant turn, durable and replayable.
            """
            CREATE TABLE messages (
                id               TEXT PRIMARY KEY,
                conversation_id  TEXT NOT NULL REFERENCES conversations(id),
                role             TEXT NOT NULL,
                content          TEXT NOT NULL,
                token_count      INTEGER,
                created_at       TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_messages_conversation ON messages(conversation_id, created_at)",
            "CREATE INDEX idx_conversations_session ON conversations(session_id)",
            # Fact memory with MANDATORY provenance and non-destructive
            # conflict versioning. source_type / source_ref / created_by /
            # supporting_text are NOT NULL: the schema itself forbids a fact
            # without provenance (MEMORY.md §1/§3; the one thing that can't
            # be retrofitted). is_current + superseded_by/at implement
            # "latest wins, old retained and auditable" — a conflict never
            # deletes or overwrites a row.
            """
            CREATE TABLE facts (
                id               TEXT PRIMARY KEY,
                subject          TEXT NOT NULL,
                value            TEXT NOT NULL,
                confidence       REAL NOT NULL,
                source_type      TEXT NOT NULL,
                source_ref       TEXT NOT NULL,
                created_by       TEXT NOT NULL,
                supporting_text  TEXT NOT NULL,
                is_current       INTEGER NOT NULL DEFAULT 1,
                superseded_by    TEXT REFERENCES facts(id),
                superseded_at    TEXT,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_facts_subject_current ON facts(subject, is_current)",
            "CREATE INDEX idx_facts_source_ref ON facts(source_ref)",
        ),
    ),
    Migration(
        version=2,
        name="fact_embedding_status",
        statements=(
            # Phase 3B: a fact now also lives, best-effort, in the vector
            # store — this tracks whether that side of the write succeeded.
            # SQLite stays the source of truth regardless (Task 3's
            # consistency model): a fact with embedded=0 still EXISTS and is
            # still structurally recallable; it's just not yet semantically
            # searchable. MemoryManager.reembed_pending() queries
            # `WHERE embedded = 0` to backfill it — no orphan vectors, no
            # lost facts, no silent data loss on a partial two-store write.
            "ALTER TABLE facts ADD COLUMN embedded INTEGER NOT NULL DEFAULT 0",
        ),
    ),
    Migration(
        version=3,
        name="knowledge",
        statements=(
            # Knowledge (Phase 4) is NOT memory — a separate table, a
            # separate manager, a separate lifecycle (KNOWLEDGE_SYSTEM.md
            # §1: "represents authoritative information... without
            # depending on previous conversations"). The vault's own
            # markdown files remain the source of truth
            # (KNOWLEDGE_PIPELINE.md §11); this table is bookkeeping so
            # incremental re-indexing can tell unchanged/changed/deleted
            # apart without re-embedding everything every time.
            # content_hash + mtime: mtime is a cheap pre-check (skip
            # re-reading a file whose mtime matches); content_hash is the
            # authoritative "did this actually change" comparison, so a
            # touch-without-edit doesn't trigger a pointless re-embed.
            """
            CREATE TABLE knowledge_documents (
                id            TEXT PRIMARY KEY,
                vault_name    TEXT NOT NULL,
                doc_path      TEXT NOT NULL,
                content_hash  TEXT NOT NULL,
                mtime         REAL NOT NULL,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                UNIQUE(vault_name, doc_path)
            )
            """,
            # One row per chunk. MANDATORY source attribution: document_id
            # (FK, NOT NULL) traces every chunk back to its document; the
            # chunk's own TEXT lives here (authoritative), never duplicated
            # into the vector store's payload (KNOWLEDGE_SYSTEM.md §9/
            # DATABASE.md §14: "Qdrant never stores original documents" —
            # not even a chunk-sized excerpt of one). ``embedded`` mirrors
            # facts.embedded: the same two-store consistency model.
            """
            CREATE TABLE knowledge_chunks (
                id           TEXT PRIMARY KEY,
                document_id  TEXT NOT NULL REFERENCES knowledge_documents(id),
                chunk_index  INTEGER NOT NULL,
                section      TEXT,
                text         TEXT NOT NULL,
                embedded     INTEGER NOT NULL DEFAULT 0,
                created_at   TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_knowledge_chunks_document ON knowledge_chunks(document_id)",
            "CREATE INDEX idx_knowledge_documents_vault "
            "ON knowledge_documents(vault_name, doc_path)",
        ),
    ),
    Migration(
        version=4,
        name="workflows",
        statements=(
            # Automation (Phase 5) persists here so the schedule SURVIVES A
            # RESTART (reuses the Phase 3 Database Manager — no new storage,
            # PROJECT_RULES §21). ``definition`` is the canonical JSON of the
            # approvable content (name/description/trigger/steps/ceilings);
            # ``definition_hash`` is sha256 over the trigger+steps+ceilings of
            # that (see WorkflowManager). ``approved_hash`` is the hash the
            # owner approved — NULL until approved, and stale the moment the
            # definition changes, which is exactly how an edit voids a prior
            # approval (WORKFLOW_ENGINE.md §17). ``next_run_at`` is an epoch
            # float the scheduler reloads on startup so a nightly job resumes
            # its cadence across restarts.
            """
            CREATE TABLE workflows (
                id               TEXT PRIMARY KEY,
                name             TEXT NOT NULL,
                description      TEXT NOT NULL,
                definition       TEXT NOT NULL,
                definition_hash  TEXT NOT NULL,
                approved_hash    TEXT,
                enabled          INTEGER NOT NULL DEFAULT 1,
                next_run_at      REAL,
                last_run_at      TEXT,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            )
            """,
            # One row per execution attempt. ``trigger`` is 'scheduled'
            # (always unattended) or 'manual'; ``attended`` records whether a
            # human approval channel was present — so the owner can tell a
            # 3am scheduled run from one they watched. ``correlation_id`` ties
            # this row to every per-step Tool Manager audit entry of the same
            # run (the audit log stamps the same id), which is how an entire
            # overnight run is reconstructed from the audit log alone.
            """
            CREATE TABLE workflow_runs (
                id                 TEXT PRIMARY KEY,
                workflow_id        TEXT NOT NULL REFERENCES workflows(id),
                trigger            TEXT NOT NULL,
                attended           INTEGER NOT NULL,
                status             TEXT NOT NULL,
                started_at         TEXT NOT NULL,
                finished_at        TEXT,
                actions_attempted  INTEGER NOT NULL DEFAULT 0,
                actions_succeeded  INTEGER NOT NULL DEFAULT 0,
                reason             TEXT NOT NULL DEFAULT '',
                correlation_id     TEXT NOT NULL
            )
            """,
            # The VISIBLE-failure surface (Phase 5 core rule: silence is a
            # bug). A refused/failed/ceiling-stopped unattended run, or a
            # definition needing re-approval, writes a row here; the owner's
            # UI shows the unacknowledged set. Not a log line nobody reads.
            """
            CREATE TABLE workflow_notifications (
                id            TEXT PRIMARY KEY,
                workflow_id   TEXT NOT NULL REFERENCES workflows(id),
                run_id        TEXT REFERENCES workflow_runs(id),
                kind          TEXT NOT NULL,
                message       TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                acknowledged  INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX idx_workflow_runs_workflow ON workflow_runs(workflow_id)",
            "CREATE INDEX idx_workflow_notifications_open "
            "ON workflow_notifications(acknowledged, created_at)",
        ),
    ),
    Migration(
        version=5,
        name="cowork_zone_skeleton",
        statements=(
            # COWORK_ZONE.md §10's four coordination tables. The remaining
            # §10 tables (content_*, lead_records, approval_requests,
            # guardrail_events, cowork_audit, autonomy_policies, peer_tiers)
            # belong to later rollout phases (§18) and are deliberately
            # absent — a table nothing can write to is schema debt, not
            # preparation. channel_threads and channel_messages were in
            # that list until migration 6 below, which is what the channel
            # layer writing to them looks like.
            #
            # ENGINE NOTE. §10 is titled "Data Model (PostgreSQL)" and
            # PROJECT_RULES §13 puts Tasks in PostgreSQL. This project runs
            # SQLite behind the Database Manager (the deviation Phase 3
            # recorded and DATABASE.md §18 discusses), so these tables are
            # created here in the same append-only mechanism as every other
            # table, with deliberately portable SQL: no engine-specific
            # types, no ON CONFLICT ... RETURNING, no advisory-lock calls.
            # Moving to PostgreSQL later reimplements DatabaseManager, not
            # these repositories.
            #
            # Timestamps are TEXT ISO-8601 UTC, matching every existing
            # table here. Booleans are INTEGER 0/1 (SQLite has no BOOLEAN),
            # likewise consistent with workflow_runs.attended above.
            """
            CREATE TABLE cowork_zones (
                id            TEXT PRIMARY KEY,
                name          TEXT NOT NULL UNIQUE,
                status        TEXT NOT NULL,
                kill_switch   INTEGER NOT NULL DEFAULT 0,
                paused_reason TEXT,
                quota_json    TEXT NOT NULL DEFAULT '{}',
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            )
            """,
            # §10 declares capabilities[] and permission_scopes[] as arrays.
            # SQLite has no array type; stored as JSON arrays in TEXT, which
            # is how the ORM-free repositories read them back. Recorded in
            # DATABASE.md rather than left as a silent shape change.
            #
            # UNIQUE(zone_id, agent_name): an agent is a member of a zone
            # once. §3.3 gives each agent exactly one domain, so a duplicate
            # membership row is a bug, not a supported configuration.
            """
            CREATE TABLE cowork_members (
                id                TEXT PRIMARY KEY,
                zone_id           TEXT NOT NULL REFERENCES cowork_zones(id),
                agent_name        TEXT NOT NULL,
                capabilities      TEXT NOT NULL DEFAULT '[]',
                permission_scopes TEXT NOT NULL DEFAULT '[]',
                enabled           INTEGER NOT NULL DEFAULT 1,
                created_at        TEXT NOT NULL,
                UNIQUE (zone_id, agent_name)
            )
            """,
            # The Zone Board (§5). Two columns are additions to §10, each
            # required by a rule §10 itself does not carry:
            #
            #   available_at - the backoff gate. §5.2 requires
            #     "failed -> retry (backoff) -> queued", and without a
            #     next-attempt timestamp a backed-off task returned to
            #     'queued' is immediately claimable again, making the
            #     backoff a no-op.
            #   dedupe_key is NULLABLE, and the UNIQUE index below is
            #     partial, so tasks with no natural idempotency key do not
            #     all collide on NULL.
            """
            CREATE TABLE cowork_tasks (
                id               TEXT PRIMARY KEY,
                zone_id          TEXT NOT NULL REFERENCES cowork_zones(id),
                type             TEXT NOT NULL,
                status           TEXT NOT NULL,
                priority         INTEGER NOT NULL DEFAULT 50,
                payload_json     TEXT NOT NULL DEFAULT '{}',
                dedupe_key       TEXT,
                lease_owner      TEXT,
                lease_expires_at TEXT,
                available_at     TEXT,
                attempt_count    INTEGER NOT NULL DEFAULT 0,
                max_attempts     INTEGER NOT NULL DEFAULT 3,
                correlation_id   TEXT NOT NULL,
                result_json      TEXT,
                error_json       TEXT,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            )
            """,
            # §10's UNIQUE(zone_id, dedupe_key), as a partial index so it
            # applies only to tasks that actually carry a key. This index IS
            # the dedupe guarantee (§5.2 "re-delivered webhooks collapse
            # into the existing task") — the repository relies on the
            # database to reject the second insert rather than on a
            # check-then-insert, which would race.
            "CREATE UNIQUE INDEX idx_cowork_tasks_dedupe "
            "ON cowork_tasks(zone_id, dedupe_key) WHERE dedupe_key IS NOT NULL",
            # The claim query's access path: claimable work in a zone,
            # highest priority first, oldest first within a priority.
            "CREATE INDEX idx_cowork_tasks_claimable "
            "ON cowork_tasks(zone_id, status, priority DESC, created_at)",
            # The lease-expiry sweep's access path.
            "CREATE INDEX idx_cowork_tasks_lease "
            "ON cowork_tasks(status, lease_expires_at)",
            # §5.3's surface locks. surface_key is the PRIMARY KEY, which is
            # what makes "exactly one holder" a schema guarantee rather than
            # an application convention: a second acquirer's INSERT fails on
            # the key, and it receives SurfaceBusy.
            #
            # §5.3 says "advisory locks in Postgres", but §10 defines this
            # table with an expires_at. Those are different mechanisms:
            # pg advisory locks are session-scoped, have no TTL, are
            # invisible to queries, and vanish on disconnect. The spec's own
            # stated requirements — TTL-bounded, released on task
            # completion, observable — describe the table, so the table is
            # what is built. It is also portable unchanged.
            """
            CREATE TABLE surface_locks (
                surface_key  TEXT PRIMARY KEY,
                zone_id      TEXT NOT NULL REFERENCES cowork_zones(id),
                holder_agent TEXT NOT NULL,
                acquired_at  TEXT NOT NULL,
                expires_at   TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_surface_locks_zone ON surface_locks(zone_id, expires_at)",
        ),
    ),
    Migration(
        version=6,
        name="channel_layer",
        statements=(
            # COWORK_ZONE.md §10's two channel tables. Same engine note as
            # migration 5: portable SQL only, TEXT ISO-8601 UTC timestamps,
            # INTEGER 0/1 booleans, no engine-specific syntax.
            #
            # §10 gives channel_threads exactly these columns. Three are
            # additions: created_at/updated_at, consistent with every other
            # table here and needed by the UI's ordering, and
            # peer_display_name, which normalization already produces and
            # the lane view needs so a thread reads as a person rather than
            # a numeric id.
            """
            CREATE TABLE channel_threads (
                id                 TEXT PRIMARY KEY,
                zone_id            TEXT NOT NULL REFERENCES cowork_zones(id),
                channel            TEXT NOT NULL,
                external_thread_id TEXT NOT NULL,
                peer_id            TEXT NOT NULL,
                peer_display_name  TEXT,
                peer_tier          TEXT,
                state              TEXT NOT NULL,
                last_inbound_at    TEXT,
                last_outbound_at   TEXT,
                memory_ref         TEXT,
                created_at         TEXT NOT NULL,
                updated_at         TEXT NOT NULL,
                UNIQUE (channel, external_thread_id)
            )
            """,
            "CREATE INDEX idx_channel_threads_zone ON channel_threads(zone_id, channel)",
            # channel_messages, with three stated departures from §10.
            #
            # 1. ``channel`` is denormalized onto this table. §10 declares
            #    UNIQUE(channel, external_message_id) here, but channel
            #    lives on channel_threads — and no engine can constrain
            #    uniqueness across a join. The alternatives were to weaken
            #    the constraint to (thread_id, external_message_id), which
            #    would let one vendor message id recur under two threads of
            #    the same channel (exactly the redelivery case the
            #    constraint exists to stop), or to carry one column. The
            #    column is carried, and §10's constraint is enforced as
            #    written.
            #
            # 2. ``body`` rather than §10's ``body_ref``. A _ref implies a
            #    blob store to point at; this project has none, so the
            #    reference would point at nothing. The privacy rule
            #    body_ref exists to serve is §9's — message bodies must not
            #    travel in event payloads — and that is honoured where it
            #    actually applies: channel events carry the message id, and
            #    the body stays in this row.
            #
            # 3. The autonomy_level, guardrail_json, model, provider,
            #    recallable_until and recalled_at columns are absent. Every
            #    one of them is written by machinery that arrives in §18's
            #    Phase 2 or later — autonomy, guardrails, the AI Manager,
            #    the recall window. Migration 5 declined to create tables
            #    nothing could write to; a column nothing can write is the
            #    same debt at smaller scale, and ALTER TABLE ADD COLUMN is
            #    portable and cheap when the phase that writes them lands.
            #
            # external_message_id is NULLABLE because of how outbound
            # idempotency works (see the repository): the row is inserted
            # to reserve idempotency_key BEFORE the vendor is called, and
            # the id the vendor returns is written back after. Reserving
            # first is what makes concurrent duplicate sends impossible —
            # the second insert loses on the unique index — where a
            # check-then-send would race.
            """
            CREATE TABLE channel_messages (
                id                  TEXT PRIMARY KEY,
                thread_id           TEXT NOT NULL REFERENCES channel_threads(id),
                channel             TEXT NOT NULL,
                direction           TEXT NOT NULL,
                external_message_id TEXT,
                body                TEXT NOT NULL,
                media_json          TEXT NOT NULL DEFAULT '{}',
                idempotency_key     TEXT,
                correlation_id      TEXT NOT NULL,
                created_at          TEXT NOT NULL
            )
            """,
            # §10's UNIQUE(channel, external_message_id), partial so the
            # not-yet-sent outbound rows above do not all collide on NULL.
            # This index IS the inbound dedupe guarantee: a redelivered
            # update loses on insert rather than on a prior SELECT.
            "CREATE UNIQUE INDEX idx_channel_messages_external "
            "ON channel_messages(channel, external_message_id) "
            "WHERE external_message_id IS NOT NULL",
            # §3.2: "every outbound carries an idempotency_key; duplicates
            # are dropped, not resent." Partial for the same reason —
            # inbound rows carry no key.
            "CREATE UNIQUE INDEX idx_channel_messages_idempotency "
            "ON channel_messages(idempotency_key) "
            "WHERE idempotency_key IS NOT NULL",
            # The thread-history read path (fetch_thread, the UI timeline).
            "CREATE INDEX idx_channel_messages_thread "
            "ON channel_messages(thread_id, created_at)",
        ),
    ),
    Migration(
        version=7,
        name="autonomy_and_governance",
        statements=(
            # COWORK_ZONE.md §10's governance tables, for Phase 2a. The
            # content-side tables (content_items, content_assets,
            # publications, content_metrics, lead_records) and
            # autonomy_policies remain deferred.
            #
            # autonomy_policies is deferred deliberately even though the
            # policy service ships here: §7.2's decision matrix is static
            # configuration, and nothing in 2a writes a policy row. The
            # table exists for runtime overrides — quota demotion,
            # per-peer exceptions — which arrive with the phase that
            # writes them. Same rule migration 5 applied.
            #
            # §7.3 point 1: "L3 requires an explicit peer_tier = A row.
            # There is no default to autonomous." A peer with no row here
            # therefore gets the unknown-peer level, and the absence of a
            # row is meaningful — which is why nothing auto-creates one.
            """
            CREATE TABLE peer_tiers (
                id             TEXT PRIMARY KEY,
                zone_id        TEXT NOT NULL REFERENCES cowork_zones(id),
                channel        TEXT NOT NULL,
                peer_id        TEXT NOT NULL,
                tier           TEXT NOT NULL,
                shadow_until   TEXT,
                agreement_rate REAL,
                sample_size    INTEGER NOT NULL DEFAULT 0,
                notes          TEXT,
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL,
                UNIQUE (zone_id, channel, peer_id)
            )
            """,
            # §8's per-check record. subject_type/subject_id are generic
            # because §8 runs the same pipeline over an inbound message,
            # an outbound draft and (later) a content item.
            """
            CREATE TABLE guardrail_events (
                id           TEXT PRIMARY KEY,
                zone_id      TEXT NOT NULL REFERENCES cowork_zones(id),
                subject_type TEXT NOT NULL,
                subject_id   TEXT NOT NULL,
                guardrail    TEXT NOT NULL,
                severity     TEXT NOT NULL,
                passed       INTEGER NOT NULL,
                reason       TEXT NOT NULL DEFAULT '',
                created_at   TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_guardrail_events_subject "
            "ON guardrail_events(subject_type, subject_id)",
            "CREATE INDEX idx_guardrail_events_zone "
            "ON guardrail_events(zone_id, created_at)",
            # §7.3 point 9 / §10's cowork_audit. Four departures from
            # §10's column list, each because §7.3 point 9 requires
            # something §10 has nowhere to put:
            #
            #   final_text replaces payload_ref. §7.3 point 9 lists "final
            #     text" among the required fields, and a _ref implies a
            #     store to reference that does not exist (the same
            #     reasoning that made channel_messages.body_ref a body).
            #   guardrail_json - §7.3 point 9 requires "guardrail
            #     results"; §10 carries only policy_json.
            #   prev_hash / entry_hash - the hash chain. §10 says
            #     "append-only" in a comment, which is a property no
            #     schema can enforce: SQL has no append-only table. The
            #     project already has a stronger, working notion of it in
            #     backend/security/audit.py, so the technique is reused
            #     here rather than run as a second, separate audit store.
            #     Editing or deleting any row breaks every link after it.
            #
            # Nothing UPDATEs or DELETEs this table. That is enforced by
            # the repository exposing only an append, and detectable after
            # the fact by the chain.
            """
            CREATE TABLE cowork_audit (
                id             TEXT PRIMARY KEY,
                zone_id        TEXT NOT NULL REFERENCES cowork_zones(id),
                actor_agent    TEXT NOT NULL,
                action         TEXT NOT NULL,
                autonomy_level TEXT,
                policy_json    TEXT NOT NULL DEFAULT '{}',
                guardrail_json TEXT NOT NULL DEFAULT '[]',
                prompt_hash    TEXT,
                model          TEXT,
                provider       TEXT,
                final_text     TEXT,
                correlation_id TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                prev_hash      TEXT NOT NULL,
                entry_hash     TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_cowork_audit_zone ON cowork_audit(zone_id, created_at)",
            "CREATE INDEX idx_cowork_audit_correlation ON cowork_audit(correlation_id)",
            # §10's approval_requests, arriving one phase earlier than
            # planned. L1's "draft delivered to the owner, sent only if
            # they say so" and L2's "sent only after /approve" are the
            # same pending-decision mechanism; only the policy verdict
            # that created the row differs. Building a separate drafts
            # table for L1 and a near-identical approvals table for L2
            # would be two names for one thing.
            #
            # Two columns added to §10's list:
            #   draft_text - §10 assumes the subject row holds the
            #     content. A draft has no other subject; this IS the
            #     content, and it must survive a restart (nothing about a
            #     pending decision may live in memory).
            #   short_id - a 6-character handle. The decision surface is a
            #     Telegram chat where the owner types the id by hand, and
            #     §10 predates there being a chat command surface at all.
            #     Unique per zone, not globally, so it stays short.
            """
            CREATE TABLE approval_requests (
                id                 TEXT PRIMARY KEY,
                zone_id            TEXT NOT NULL REFERENCES cowork_zones(id),
                short_id           TEXT NOT NULL,
                subject_type       TEXT NOT NULL,
                subject_id         TEXT NOT NULL,
                autonomy_level     TEXT NOT NULL,
                draft_text         TEXT NOT NULL,
                thread_id          TEXT REFERENCES channel_threads(id),
                correlation_id     TEXT NOT NULL,
                requested_at       TEXT NOT NULL,
                decided_at         TEXT,
                decision           TEXT,
                decided_by         TEXT,
                sent_text          TEXT,
                channel_message_id TEXT,
                UNIQUE (zone_id, short_id)
            )
            """,
            # The open-decisions query: what is still pending, oldest
            # first. Partial so decided rows do not bloat it.
            "CREATE INDEX idx_approval_requests_pending "
            "ON approval_requests(zone_id, requested_at) WHERE decision IS NULL",
            "CREATE INDEX idx_approval_requests_correlation "
            "ON approval_requests(correlation_id)",
        ),
    ),
    Migration(
        version=8,
        name="recall_window",
        statements=(
            # COWORK_ZONE.md §10's two recall columns, arriving with the
            # phase that writes them — migration 6 deferred them with
            # exactly this in mind, and ALTER TABLE ADD COLUMN is
            # portable and non-rewriting.
            #
            # Both NULL for every existing row and for every message that
            # was never sent autonomously, which is the honest encoding:
            # a message with no recall deadline was never recallable, as
            # distinct from one whose window has closed (deadline in the
            # past) or one already withdrawn (recalled_at set). The
            # recall path needs all three states distinguishable, because
            # "you cannot undo that" and "you already did" are different
            # answers to the owner.
            "ALTER TABLE channel_messages ADD COLUMN recallable_until TEXT",
            "ALTER TABLE channel_messages ADD COLUMN recalled_at TEXT",
            # The /undo lookup: what is still inside its window, newest
            # first. Partial, because only autonomous sends carry a
            # deadline at all.
            "CREATE INDEX idx_channel_messages_recallable "
            "ON channel_messages(channel, recallable_until) "
            "WHERE recallable_until IS NOT NULL AND recalled_at IS NULL",
        ),
    ),
    Migration(
        version=9,
        name="draft_card_reference",
        statements=(
            # The id of the message the draft card was delivered as.
            #
            # §10 has no column for it because §10 predates the card
            # being interactive. Two things need it: a button tap, which
            # arrives carrying the card's message id and nothing else,
            # and a reply-to-edit, which is matched by the id of the
            # message the owner replied to. Without it the only way to
            # name a draft is to type its short id — the friction this
            # phase exists to remove.
            #
            # Nullable, and NULL is meaningful: a draft whose card failed
            # to deliver has no card to tap or reply to, and the typed
            # path is still how it gets decided.
            "ALTER TABLE approval_requests ADD COLUMN card_message_id TEXT",
            # The tap/reply lookup: card id -> pending approval. Partial,
            # because a decided row is not a target.
            "CREATE INDEX idx_approval_requests_card "
            "ON approval_requests(card_message_id) "
            "WHERE card_message_id IS NOT NULL AND decision IS NULL",
        ),
    ),
)
