# ⚙️ CONFIGURATION.md

> **Status:** Production
> **Purpose:** Defines how configuration is managed throughout the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

The Configuration System provides centralized, secure, and environment-aware configuration for every subsystem.

Configuration must be

- Centralized
- Type-safe
- Secure
- Versioned
- Environment-specific
- Reloadable where possible

Configuration is never hardcoded.

---

# 2. Architecture

```
Environment Variables

↓

Configuration Loader

↓

Configuration Validator

↓

Configuration Manager

↓

Application Services
```

Every component receives configuration through dependency injection.

---

# 3. Responsibilities

The Configuration Manager is responsible for

- Loading configuration
- Validation
- Secret management
- Environment selection
- Runtime access
- Default values
- Configuration caching

---

# 4. Configuration Sources

Configuration may originate from

Priority

1. Environment Variables
2. .env Files
3. Configuration Files
4. Built-in Defaults

Higher priority always overrides lower priority.

---

# 5. Environment Types

Supported environments

Development

Testing

Staging

Production

Each environment may override default settings.

---

# 6. Directory Structure

```
config/

    app.py

    database.py

    ai.py

    memory.py

    workflow.py

    security.py

    logging.py

    tools.py

    frontend.py

    cowork.py
```

Each subsystem owns its configuration module.

---

# 7. Environment Variables

Examples

```
APP_ENV

APP_NAME

API_PORT

DEBUG

LOG_LEVEL
```

Environment variables must follow uppercase snake_case naming.

---

# 8. AI Configuration

Configuration includes

- Default Provider
- Default Model
- Temperature
- Max Tokens
- Context Size
- Streaming
- Timeout
- Retry Policy

Provider-specific settings remain isolated.

---

# 9. Database Configuration

Settings

- PostgreSQL URL
- Redis URL
- Qdrant URL
- Connection Pool Size
- Timeout
- Retry Count

Connections are configured externally.

---

# 10. Memory Configuration

Parameters

- Memory Limits
- Embedding Model
- Similarity Threshold
- Compression Settings
- Retention Policy

Memory behavior is fully configurable.

---

# 11. Knowledge Configuration

Options

- Vault Location
- Chunk Size
- Chunk Overlap
- Embedding Provider
- Auto Indexing
- File Watcher

Knowledge indexing behavior should be configurable.

---

# 12. Workflow Configuration

Settings

- Default Executor
- Timeout
- Retry Count
- Parallel Limit
- Queue Size

Execution behavior must not be hardcoded.

---

# 13. Tool Configuration

Each tool defines

- Enabled
- Permission Level
- Timeout
- Working Directory
- Resource Limits

Disabled tools cannot be executed.

---

# 14. Logging Configuration

Options

- Log Level
- Log Directory
- Rotation
- Retention
- Console Output
- Structured Logging

Logging configuration is environment-specific.

---

# 15. Security Configuration

Security settings

- JWT Secret
- Token Lifetime
- Encryption Keys
- Rate Limits
- Session Timeout

Secrets must never exist inside source code.

---

# 16. Desktop Configuration

Frontend configuration includes

- Theme
- Language
- Notifications
- Window Size
- Startup Behavior
- Auto Update

Desktop preferences are stored separately from backend configuration.

---

# 16b. Cowork Zone Configuration

`config/cowork.py` (`COWORK_ZONE.md` §16). Contains no secrets, and none
may be added: adapter tokens, the Telegram bot token and Graph API
credentials resolve through the secret store at the point of use, which
is why the `channels` section carries adapter *names* and rate limits
rather than keys (§18, `SECURITY.md` §6).

Sections, per §16 of that document:

```
zones:      [{name, enabled, timezone, members[], quotas{}, watermarks{},
              lease_seconds, surface_lock_seconds, worker_concurrency,
              poll_interval_seconds}]
channels:   {telegram: {enabled, adapter, owner_chat_id,
                        rate_limit: {burst, per_second},
                        poll_timeout_seconds}}
autonomy:   {levels: {A, B, unknown, group -> L0..L3},
             recall_seconds, recall_notice, shadow_days, promotion_threshold,
             promotion_min_exchanges, denylist_topics[],
             disclosure_enabled, disclosure_footer,
             peers[{channel, peer_id, tier, notes}], system_prompt}
guardrails: {enabled[], fail_mode, duplicate_window_seconds,
             max_outbound_per_peer_hour}
content:    {}   -- shape reserved, inert
workflows:  {}   -- shape reserved, inert
```

`zones`, `watermarks` and `quotas` were load-bearing from Phase 0;
`channels` became load-bearing in Phase 1; `autonomy` and `guardrails`
in Phase 2a.

### The `autonomy` and `guardrails` sections (Phase 2a)

**The vocabularies are duplicated as literals, deliberately.** This
module's invariant is that it imports nothing from `backend/` — that is
what keeps `/config` data-only while the Configuration Manager does not
exist — so `AUTONOMY_LEVELS` and `PEER_TIERS` are string tuples rather
than the enums. A structural test asserts they match `AutonomyLevel` and
`PeerTier` exactly, so a divergence fails the build instead of shipping a
configuration nobody can express.

**Config seeds peer tiers; it does not grant them.** A peer seeded as
tier A is *eligible* for L3 and still runs at L1 until shadow mode
measures agreement (§7.3 point 7). Otherwise the tier would be exactly
the hopeful config flag §7.3 exists to replace.

**Validation refuses three things that would otherwise fail silently.**
A tier with no configured level, because there is no sensible fallback
for a missing autonomy level. A seeded peer whose tier is not a known
tier, because it would resolve to the unknown-peer level — which looks
like the whitelist working while it is being ignored. And
`fail_mode` other than `closed`: §8 is not ambiguous, and a pipeline that
can be configured to pass on error is not a guardrail pipeline. The field
exists so the value is visible, not so it can change.

A peer cannot be seeded as tier `group`. That tier describes a thread
shape, not a person.

**`recall_seconds` is a judgement about people, not about the API.**
Telegram lets a bot delete its own message for 48 hours, so the vendor is
not the binding constraint — 90 seconds is how long the owner
realistically has to notice a wrong message, and the deadline is enforced
in application code so the configured value is the real one.

**`disclosure_enabled` defaults to on for every tier including A** (§7.3
point 8 leaves the choice to the owner; this is the owner's recorded
decision). **`system_prompt` is one configurable prompt and explicitly
not voice-matching** — `backend/core/persona.py` is a different voice for
a different audience and is deliberately not reused.

**The no-secret-shaped-values test carries two narrow exclusions.**
`autonomy.denylist_topics` and `guardrails.enabled` are vocabulary rather
than values: the first has to name "password" and "otp" in order to block
them, the second names `SecretLeakGuard`. A second test asserts both
still contain what they should, so an exclusion cannot quietly become a
hole. The remaining sections exist
with validated defaults so the shape is fixed and a later phase adds
behaviour rather than schema. Quotas are validated and persisted but
unenforced: there is still no LLM call to meter, and outbound volume is
paced by the channel limiter rather than by a quota.

### The `channels` section (Phase 1)

**Telegram is disabled by default, and that default is a safety
control** rather than a convenience — see `SECURITY.md` §6d's three
configuration locks, which are what actually prevents an autonomous
message from reaching anybody. A channel enabled by default would also
have the zone poll an API it has no credential for on every start.

**`adapter` names both the adapter and the credential it resolves.** The
two are one string rather than two fields: an adapter and the secret it
authenticates with are the same choice, and splitting them invites a
configuration where the Telegram adapter resolves the Instagram key.
Pointing it at a name the keychain does not hold is also how a staging or
test run gets a channel that refuses cleanly instead of reaching the real
vendor — which is exactly what the bootstrap tests do, so that a test run
on a developer machine with a real bot token cannot consume the owner's
actual Telegram updates.
Enabling it without a stored bot token is not fatal — the adapter
resolves lazily, `GET /api/v1/cowork/channels` reports why, and nothing
else degrades.

**`instagram` is absent**, though §16 lists it. The Instagram adapter
arrives in `COWORK_ZONE.md` §18's Phase 3 with a real account and real
payloads; a configuration section for an adapter that cannot be
constructed is a setting nobody can set correctly.

**Rate limits are validated for usability, not just for type.** A burst
below one makes every send wait forever and a non-positive refill makes
the bucket never refill — both would surface as the channel silently
hanging, which is the worst way to find a configuration mistake.

**`owner_chat_id` is configuration, not a secret — and still not
committed.** It is an identifier, the same kind of thing as a username,
but one person's, and a value committed to a repository stays in it. It
is read from `JARVIS_TELEGRAM_OWNER_CHAT_ID` at startup, with the
committed default left `None` so a fresh checkout runs observe-only. A
blank value counts as unset. `COWORK_ZONE.md` §14 makes it the
basis of owner authentication for control commands; nothing reads it yet,
because the command grammar is Phase 2. The structural test that fails
the build when a secret-shaped value appears in a default covers this
section too.

**Watermarks take two thresholds, not one.** `queue_high` engages
backpressure and `queue_resume` releases it; a single threshold makes a
board hovering at the limit flip between accepting and refusing on every
submission. Validation rejects `queue_resume >= queue_high`.

### Placement deviation, stated

Every other file in `/config` is a placeholder declaring that directory
data-only — "no logic, no classes, no I/O" — with loading and validation
belonging to `backend/config/`, the Configuration Manager. That manager
is not yet implemented, while §16 requires this configuration be
"validated at startup".

So `config/cowork.py` holds the typed shape, the defaults, and a **pure**
`validate()`. The "no I/O" half of the convention holds exactly: the file
opens nothing, reads no environment, and imports nothing from `backend/`.
When the Configuration Manager lands it takes over loading and
precedence; these dataclasses become the schema it loads into, and
`validate()` moves behind its `IConfiguration.validate()`.

---

# 17. Validation

Every configuration value is validated.

Validation includes

- Required fields
- Type checking
- Range validation
- Enum validation
- Path validation

Invalid configuration prevents application startup.

Validators should report **every** problem found rather than raising on
the first, so a misconfigured file is fixed in one pass instead of one
restart per mistake, and each message should name the offending field
(`config/cowork.py` is the current reference implementation of both).

---

# 18. Secret Management

Sensitive values include

- API Keys
- Tokens
- Database Passwords
- Encryption Keys

Rules

- Never commit secrets
- Never log secrets
- Never expose secrets through APIs

---

# 19. Runtime Reloading

Some configuration may be reloaded without restarting.

Examples

- Logging level
- Feature flags
- UI preferences

Critical infrastructure settings require restart.

---

# 20. Feature Flags

Feature flags enable controlled rollout.

Examples

- Vision
- Voice
- Automation
- Self Improvement
- Experimental Agents

Flags should default to safe values.

---

# 21. Configuration Access

Application components access configuration only through the Configuration Manager.

```
Service

↓

Configuration Manager

↓

Validated Configuration
```

Direct file access is prohibited.

---

# 22. Backup & Recovery

Configuration backups should include

- Version
- Timestamp
- Environment
- Checksum

Backups must exclude secrets unless encrypted.

---

# 23. Monitoring

Configuration metrics

- Loaded Environment
- Validation Status
- Reload Count
- Missing Values
- Invalid Keys

Configuration health is exposed through monitoring.

---

# 24. Future Enhancements

Planned capabilities

- Remote Configuration
- Dynamic Feature Flags
- Configuration Profiles
- Cloud Secret Managers
- Live Synchronization
- Policy-based Configuration

The architecture should support these features without redesign.

---

# 25. Design Rules

Mandatory rules

- Configuration must be externalized.
- Secrets must never be hardcoded.
- Every value must be validated.
- Components use dependency injection.
- Environment variables override defaults.
- Invalid configuration blocks startup.
- Feature flags control experimental features.

---

# 26. Summary

The Configuration System provides a centralized, secure, and scalable mechanism for managing application settings across every subsystem of the J.A.R.V.I.S AI Operating System.

By separating configuration from code, validating every value, and protecting sensitive information, the system remains portable, maintainable, and production-ready across development, testing, staging, and production environments.