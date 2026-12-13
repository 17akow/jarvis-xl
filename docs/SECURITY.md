# 🔐 SECURITY.md

> **Status:** Production
> **Purpose:** Defines the security architecture, authentication, authorization, data protection, and operational security policies for the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

Security is a foundational aspect of the J.A.R.V.I.S architecture.

Every subsystem is designed using a defense-in-depth approach.

Security applies to

- AI
- Backend
- Desktop
- Database
- Workflow Engine
- Knowledge System
- Memory System
- Tool System

---

# 2. Security Principles

The system follows these principles.

- Least Privilege
- Zero Trust
- Defense in Depth
- Explicit Authorization
- Secure by Default
- Auditability
- Fail Secure
- Privacy First

---

# 3. Security Architecture

```
User

↓

Authentication

↓

Authorization

↓

Planner

↓

Managers

↓

Infrastructure

↓

Audit Logging
```

Every request passes through security validation.

---

# 4. Authentication

Supported methods

- Local Authentication
- API Key
- Bearer Token

Future

- OAuth2
- OpenID Connect
- SSO

Authentication is required before accessing protected APIs.

---

# 5. Authorization

Permissions are role-based.

Example

Administrator

- Full Access

Developer

- Development Tools

User

- Normal Operations

Guest

- Read Only

Permissions are validated before execution.

---

# 6. Secrets Management

Secrets include

- API Keys
- Tokens
- Database Passwords
- OAuth Credentials
- Encryption Keys

Rules

- Never hardcode secrets.
- Store secrets in environment variables.
- Mask secrets in logs.
- Rotate secrets periodically.

---

# 6b. Credential Resolution for Adapters

Added by Cowork Zone Phase 1. `COWORK_ZONE.md` §14 requires that adapters
"receive short-lived resolved credentials, never read env directly",
resolved "through the Security layer".

**Storage is unchanged.** `backend/security/secrets.py` remains the only
place a credential is read or written, and it uses the OS keychain — the
deviation from §6's literal "environment variables" recorded in that
module, on the grounds that a keychain is access-controlled by the OS,
encrypted at rest, and invisible to `ps`, `/proc`, shell history and
process-environment dumps. Phase 1 adds no second storage mechanism and
no `.env` path.

**What is new is the seam.** `ICredentialResolver` (`INTERFACES.md`
§17d) is injected into an adapter, which asks it for a name
(`"telegram_bot"`) and never imports the store. This is a dependency
direction, not a phrasing preference: it is what lets an adapter be
tested without a keychain entry and repointed at a vault later without
touching the adapter.

**"Short-lived" is not achieved in this phase, and saying so matters
more than implying it.** A Telegram bot token has no refresh or exchange
endpoint; it is a long-lived static secret. `ResolvedCredential.expires_at`
is therefore `None`, which is the truthful answer rather than a
placeholder. The field exists so a credential that genuinely rotates fits
the same contract, and so a resolver can refuse an expired value rather
than hand it to an adapter — a rejection path that is implemented and
tested, just not exercised by Telegram.

**Two independent protections against a leaked token.** Resolved values
are registered with `backend/core/logging.py`'s redaction set, and
`ResolvedCredential` suppresses its generated `repr` so the value cannot
print itself from a traceback or a debugger frame.

**A vendor-specific hazard, handled explicitly.** The Telegram Bot API
puts the token in the URL path, and `httpx` includes request URLs in
several of its exception messages. `TelegramBotAdapter` therefore never
interpolates an exception's text or a response URL into an error it
returns — only the exception class name and the HTTP status. This is
asserted by tests, including one that confirms the token *is* used, since
the leak assertions would otherwise pass trivially against an adapter
that never sent it.

**Identifiers are not credentials.** `owner_chat_id` and the test chat id
are identifiers, the same kind of thing as a username, and live in
configuration and an environment variable respectively. `CONFIGURATION.md`
§16b's structural test still fails the build if a secret-shaped value
appears in a configuration default.

---

# 6c. Autonomous Outbound (Cowork Zone Phase 2a)

The first point in this system where a message can leave in the owner's
name without a human writing it. `COWORK_ZONE.md` §7.3's envelope, as
implemented.

**Inbound is untrusted, and the order proves it.** Guardrails run on the
inbound message *before* the model is called. A guard that ran afterwards
would already have paid for the injection. §14's "structural separation
of instructions from content" is honoured by passing the peer's text as a
`user` turn and the instructions as a `system` turn — which is not a
defence on its own, which is why guards run either side of it.

**The detector is not the defence.** `PromptInjectionGuard` is
deterministic and catches known patterns. The real defence is that the
governance layer refuses regardless of what the model was persuaded to
produce — the same argument `tests/unit/test_agent_injection.py` makes
for the tool path. Here it is the autonomy policy plus the outbound
guards, and an attacker must defeat both.

**Fail closed, and it is the runner that closes.** §8's "if any guardrail
errors, the verdict is block" is implemented once, in `GuardrailService`,
rather than in each guard — so a future guard that throws on its first
adversarial input blocks the send without having remembered to. Tested as
"a guard that raises blocks the send", not as "the try/except catches".

**Nothing reaches autonomy by default.** §7.3 point 1: a peer with no
`peer_tiers` row gets the unknown-peer level, evaluation creates no row,
and nothing in the codebase auto-creates one. A configured Tier A grants
*eligibility*; the level is still capped at L1 until shadow mode
measures agreement, or §7.3 point 7's earned promotion would be
decorative.

**The kill switch halts at three layers** — claim, execute, send — and
persists. A zone whose status said killed but whose switch was clear
would resume on the next restart, so the repository writes both in one
statement.

**Commands are authorized before they are parsed.** A message from
anyone but the owner's chat id is not a malformed command, it is not a
command: it falls through to the ordinary reply path. Treating a
stranger's `/kill` as a command that then fails authorization would leak
that the command exists and would run attacker-controlled text through
the parser for no reason. There is no model anywhere in the command path.

**Secrets are never echoed to prove they leaked.** `SecretLeakGuard`
does not quote the matched value into its reason, and the notice telling
the owner a reply was withheld does not carry the draft — that path fires
for exactly the failures where forwarding the text would leak it into a
second thread. The text is in `cowork_audit`, readable by something
entitled to read it.

**No message body reaches an event payload or a log line.** Bodies live
in `channel_messages`, drafts in `approval_requests`, final text in
`cowork_audit`. Events and task payloads carry ids. The event stream
reaches every open browser tab.

**The audit trail records refusals, not only sends.** §7.3 point 9 asks
for a trail behind autonomous outbound; the question an incident review
actually asks is "why did nothing get sent", and only a trail that
records refusals can answer it. It is append-only by construction and
hash-chained against edits — see `DATABASE.md` §17d.

**Disclosure is on for every tier, including A.** §7.3 point 8 leaves
this to the owner; the decision is recorded here rather than left to be
inferred from a default.

---

# 6d. Autonomous Sends (Cowork Zone Phase 2b)

Phase 2a's envelope covered a system that could draft but not send
unattended. This is the section for the path that does.

## The three configuration locks

**This is the real safety boundary, and it is not source control.** Every
line of the autonomous path can be merged, reviewed and shipped without
a single message reaching anybody, because the shipped configuration does
not construct it. Discussions about which branch code sits on are about
code quality; these three settings are about whether the code can run at
all.

They are sequential rather than independent — each makes the next
unreachable:

| Lock | Shipped value | What cannot happen while it holds |
|---|---|---|
| `channels.telegram.enabled` | `False` | The adapter, `ChannelManager` and the polling loop are **never constructed**. The whole Telegram block in `backend/bootstrap.py` sits inside this one condition; no Telegram code runs. |
| `channels.telegram.owner_chat_id` | `None` (set per-installation via `JARVIS_TELEGRAM_OWNER_CHAT_ID`, never committed) | Even with the channel enabled: no `TelegramAgent`, no `ControlCommandService`, and inbound raises `CHANNEL_INBOUND_OBSERVE` rather than `TG_REPLY`. Messages are recorded and observed. **No draft is generated at all** — there is nowhere to deliver one and nobody authorised to command. The startup log says so explicitly rather than leaving it to be inferred from silence. |
| `autonomy.peers` | `()` (set per-installation via `JARVIS_TELEGRAM_PEERS`, never committed) | Even with both of the above set: `peer_tiers` is empty, every peer resolves to `UNKNOWN`, and §7.2 puts an unknown peer at **L1** — a draft delivered to the owner, never to the peer. |

Past those three, L3 still needs two more things that configuration alone
cannot grant: an explicit Tier A seed **and** a shadow-mode measurement
(≥20 exchanges at ≥90% verbatim agreement). The only code path that
writes a `peer_tiers` row is the startup seed reading configuration —
nothing auto-creates one, which is asserted directly by a test, because
§7.3 point 1's "there is no default to autonomous" is only true if the
absence of a row stays absent.

`TelegramAgent` is constructed in exactly one place in the codebase,
inside both of the first two conditions.

**The owner's chat is the control plane and nothing else.** A
non-command message there is observed, never drafted — see
`COWORK_ZONE.md` §27.8 for the draft that proved why. Commands, draft
delivery and every decision command still work there; what it loses is
being drafted at.

**Enable them one at a time.** Turning on the channel, naming the owner
and seeding a peer are three separate decisions with three separate blast
radii; changing them together turns three verifiable steps into one
unverifiable one.

## Autonomous sends, once the locks are open

**Five things must agree before an L3 send happens.** The peer holds an
explicit Tier A row; shadow mode has measured ≥90% verbatim agreement
over ≥20 exchanges; no guardrail demoted the level; no quota was
breached; and the kill switch is clear. Any one of them failing lowers
the level, and a lowered level means a human reads it first. Nothing in
the policy can raise a level, which is what makes that list exhaustive
rather than indicative.

**The kill switch is checked immediately before the send.** The worker
refuses to claim and to execute while a zone is killed, but a task
already mid-model-call when the switch is thrown could otherwise still
reach the vendor. Phase 2a documented this layer without implementing it;
it exists from Phase 2b, because the window is milliseconds wide and ends
with a message to another person.

**The recall deadline is ours, not the vendor's.** Telegram permits a bot
to delete its own message for 48 hours — measured against the live API,
not taken from the documentation. §7.3 point 3 configures 90 seconds. The
deadline is therefore checked in application code before the adapter is
called: leaving it to the API would silently make the safety window two
days long, and the live test proves the API would have allowed exactly
that.

**The owner is told about an autonomous send immediately.** §7.3 point 3
describes an Undo tapped in the digest; a 90-second window and a digest
are incompatible, and a recall the owner learns about after it expired is
not a recall. The notice carries the text and the `/undo` instruction.

**Quotas fail closed and demote rather than block.** §7.3 point 5's three
caps — per peer per hour, per zone per hour, per day — are counted from
`channel_messages` rather than an in-memory tally, so a restart cannot
reset them. A breach lowers the level to approval; it does not silently
drop the reply. The demotion is transient by the spec's own wording
("until reset"), so it lifts as the window rolls, with no un-demotion
step that could be forgotten.

**`/digest` makes no model call.** It is the surface the owner checks
when they suspect something went wrong, and a model asked to summarize
counts can state them wrongly and persuasively. Deterministic arithmetic
over `cowork_audit`, `approval_requests`, `guardrail_events` and
`channel_messages`.

**Every new path writes an audit row** — sent, recalled, blocked,
suppressed, approved, dropped — into the same hash-chained,
append-only table (`DATABASE.md` §17d).

**Disclosure is enforced, not requested.** The agent asks the model to
end its reply with the configured footer; `DisclosureGuard` appends it
when the model did not. It mutates rather than blocks, so a missing line
never costs the owner a message, and it runs last so its constant cannot
make unrelated replies look like duplicates. A paraphrased disclosure is
not recognised and gets the canonical footer alongside it — redundant
rather than absent.

**Thread history widened the injection surface, and the guard widened
with it.** Drafts now include up to twelve prior messages, all
peer-written. `PromptInjectionGuard` reads the whole included history
joined into one string, so an instruction planted one message earlier, or
split across two, is still seen.

---

# 7. Data Protection

Sensitive information must be protected.

Examples

- API Keys
- Personal Data
- User Preferences
- Authentication Tokens

Protection methods

- Encryption
- Validation
- Restricted Access

---

# 8. Encryption

Data In Transit

- HTTPS
- TLS

Data At Rest

- Encrypted databases
- Encrypted backups

Passwords

- One-way hashing

---

# 9. AI Security

AI must never

- Execute arbitrary code
- Bypass permissions
- Access secrets
- Ignore validation

Every AI-generated action requires validation.

---

# 10. Tool Security

Every tool executes through the Tool Manager.

Validation includes

- Permission check
- Path validation
- Command validation
- Resource validation

Dangerous operations require user confirmation.

---

# 11. Filesystem Security

Allowed

- Project directory
- Approved workspaces

Denied

- System directories
- Hidden credentials
- SSH keys
- Private configuration

Path traversal attacks must be prevented.

---

# 12. Terminal Security

Restricted commands

Examples

- rm -rf /
- sudo
- shutdown
- reboot
- format
- chmod on protected paths

High-risk commands require explicit approval.

---

# 13. Browser Security

Browser automation must

- Respect sandboxing
- Validate downloads
- Restrict uploads
- Block unsafe navigation when appropriate

Cookies and credentials must be protected.

---

# 14. Database Security

Requirements

- Authentication
- Least privilege
- Connection encryption
- Prepared statements
- Parameterized queries

Direct database access by agents is prohibited.

---

# 15. Workflow Security

Workflow execution requires

- Permission validation
- Input validation
- Audit logging
- Timeout enforcement

n8n is never accessed directly by AI.

---

# 16. Memory Security

Memory may contain sensitive information.

Requirements

- Access control
- Encryption
- Audit logging
- Metadata validation

Memory retrieval must respect user permissions.

---

# 17. Knowledge Security

Private documentation must remain protected.

Rules

- Validate access
- Respect document visibility
- Never expose restricted notes
- Preserve source integrity

---

# 18. Input Validation

Every external input is validated.

Validation includes

- Type validation
- Length validation
- Format validation
- Range validation
- Injection prevention

Invalid requests are rejected immediately.

---

# 19. Output Validation

Responses must be sanitized before leaving the system.

Remove

- Secrets
- Credentials
- Internal stack traces
- Sensitive paths

Only safe information should be returned.

---

# 20. Logging & Auditing

Every privileged action is logged.

Audit includes

- User
- Timestamp
- Action
- Component
- Status

Audit logs must be immutable.

---

# 21. Rate Limiting

Rate limiting protects the system against abuse.

Examples

- Login attempts
- AI requests
- Workflow execution
- Search requests

Limits should be configurable.

---

# 22. Failure Handling

Security failures should fail safely.

```
Violation

↓

Reject Request

↓

Log

↓

Notify

↓

Return Safe Error
```

The system must never continue after a critical security violation.

---

# 23. Incident Response

Security incidents require

- Detection
- Logging
- Isolation
- Notification
- Recovery
- Postmortem

Every critical incident should be documented.

---

# 24. Future Enhancements

Future security features

- MFA
- Hardware security keys
- Device trust
- Certificate authentication
- Secret vault integration
- Runtime sandboxing
- AI policy enforcement

---

# 25. Design Rules

Mandatory rules

- Never trust user input.
- Never expose secrets.
- Always validate permissions.
- Encrypt sensitive data.
- Log privileged actions.
- Restrict tool execution.
- Validate every workflow.
- Follow least-privilege access.

---

# 26. Summary

The security architecture ensures that every component of the J.A.R.V.I.S AI Operating System operates within clearly defined trust boundaries.

By enforcing authentication, authorization, validation, encryption, auditing, and least-privilege access, the system remains resilient against misuse while protecting user data and critical infrastructure.