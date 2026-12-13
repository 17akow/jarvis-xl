# 🔌 INTERFACES.md

> **Status:** Production
> **Purpose:** Defines the internal interfaces and contracts between components within the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

The architecture is interface-driven.

Components communicate through well-defined interfaces rather than concrete implementations.

Benefits

- Loose coupling
- Dependency inversion
- Easier testing
- Pluggable components
- Better maintainability

---

# 2. Architecture

```
Application

↓

Interface

↓

Implementation

↓

Infrastructure
```

Business logic depends only on interfaces.

---

# 3. Design Principles

All interfaces follow

- Single Responsibility
- Interface Segregation
- Dependency Inversion
- Stable Contracts
- Version Compatibility

Interfaces should remain small and focused.

---

# 4. Naming Convention

Interfaces use the `I` prefix.

Examples

```
IModelProvider

IMemoryStore

IKnowledgeProvider

IWorkflowExecutor

ITool

ILogger

IEventBus

IConfigurationProvider
```

---

# 5. AI Provider Interface

Responsibilities

- Generate responses
- Stream responses
- Generate embeddings
- Token counting
- Health checks

Required methods

```
initialize()

generate()

stream()

embed()

tokenize()

health_check()
```

Every model provider implements this contract.

---

# 6. Memory Store Interface

Responsibilities

- Store memory
- Retrieve memory
- Update memory
- Delete memory
- Search memory

Methods

```
store()

retrieve()

search()

update()

delete()
```

---

# 7. Knowledge Provider Interface

Responsibilities

- Search documents
- Retrieve chunks
- Reindex vault
- Refresh embeddings

Methods

```
search()

get_document()

reindex()

refresh()

status()
```

---

# 8. Workflow Executor Interface

Responsibilities

- Validate workflow
- Execute workflow
- Cancel workflow
- Report progress

Methods

```
validate()

execute()

cancel()

status()
```

---

# 9. Tool Interface

Every tool implements the same contract.

Methods

```
initialize()

validate()

execute()

cleanup()
```

Optional

```
health_check()
```

The Tool Manager depends only on this interface.

---

# 10. Event Bus Interface

Responsibilities

- Publish events
- Subscribe
- Unsubscribe
- Dispatch

Methods

```
publish()

subscribe()

unsubscribe()

dispatch()
```

---

# 11. Logger Interface

Responsibilities

- Structured logging
- Error logging
- Audit logging
- Metrics

Methods

```
debug()

info()

warning()

error()

critical()

audit()
```

---

# 12. Configuration Interface

Responsibilities

- Load configuration
- Validate values
- Retrieve settings

Methods

```
load()

reload()

get()

validate()
```

---

# 13. Storage Interface

Storage implementations share a common abstraction.

Methods

```
connect()

disconnect()

health()

backup()

restore()
```

Supported implementations

- PostgreSQL
- Redis
- Qdrant

---

# 14. Agent Interface

Every agent implements

```
initialize()

execute()

cancel()

status()

cleanup()
```

Agents expose identical lifecycle methods.

---

# 15. Manager Interface

Managers coordinate subsystems.

Common methods

```
initialize()

shutdown()

health()

reload()

status()
```

Every manager follows the same lifecycle.

---

# 16. Service Interface

Application services expose

```
start()

stop()

restart()

health()
```

Services remain independent from implementations.

---

# 17. Dependency Injection

```
Interface

↓

Dependency Injection

↓

Concrete Implementation
```

Components never instantiate implementations directly.

---

# 17b. Cowork Zone Interfaces

Added with the Cowork Zone skeleton (`COWORK_ZONE.md` §4). All live in
`backend/core/interfaces.py` alongside every other contract — §14 of
`DIRECTORY_STRUCTURE.md` fixes the dependency direction as
Managers → Interfaces, so a DTO appearing in an interface signature
cannot be defined under a manager without inverting it.

### `ICoworkZone`

Coordination for one bounded multi-agent workspace (§4.1).

```
initialize()               -> Result[ZoneState]
start()                    -> Result[ZoneState]
pause(reason)              -> Result[ZoneState]
resume()                   -> Result[ZoneState]
submit_task(submission)    -> Result[CoworkTask]
claim_task(agent_id)       -> Result[CoworkTask | None]
complete_task(id, result)  -> Result[None]
escalate(id, reason)       -> Result[None]
status()                   -> Result[ZoneStatus]
health()                   -> Result[HealthReport]
```

Implementation: `backend/managers/cowork/cowork_manager.py`.

**Deliberately not an `IManager`.** `IManager` (§15) declares
`health()` and `status()` returning `dict[str, Any]`; `ICoworkZone`
declares the same two names returning `Result[HealthReport]` and
`Result[ZoneStatus]`. One class cannot satisfy both contracts, and
widening the cowork contract to bare dictionaries would discard the
typing the specification asks for. The implementation is constructed and
lifecycle-driven from `backend/bootstrap.py`, where every other
non-registered singleton is wired.

**`submit_task` takes a `TaskSubmission`, not a `CoworkTask`.** §4.1
writes the method as `submit_task(task)` without defining the input
shape; it cannot be a `CoworkTask`, because the caller knows neither the
id, the timestamps, nor the status — those belong to the board.

### `IAutonomyPolicy`

```
evaluate(context: ActionContext) -> AutonomyDecision
```

Interface only — no implementation in Phase 0. Returns the decision
directly rather than a `Result`, per §4.3: a decision already encodes
refusal as `DENY`, leaving no expected-failure case for `ErrorResult`.
`async` because resolving policy reads rows through a repository, not
because any reasoning occurs — §3.4 requires implementations to be a
pure, deterministic function over policy rows and never an LLM call.

### `IGuardrail`

```
name()             -> str
severity()         -> Severity
check(candidate)   -> GuardrailResult
```

Interface only — no implementation in Phase 0. Guardrails are ordered
and **fail-closed** (§8): an implementation that raises must be treated
by its runner as a failed check, never as an exception to propagate.
`check()` may return a mutation instead of a hard block.

---

# 17c. `IEventBus`

Now implemented (`backend/events/bus.py`), having been documented in §10
since Milestone 1. Method set is §10's exactly. See `EVENT_SYSTEM.md`
for the delivery guarantees it provides and the ones it deliberately
does not.

---

# 17d. Channel Layer Interfaces

Added by Cowork Zone Phase 1 (`COWORK_ZONE.md` §18). Both live in
`backend/core/interfaces.py` for the reason §17b records: a DTO appearing
in an interface signature cannot live under a manager without inverting
the `Managers → Interfaces` dependency direction `DIRECTORY_STRUCTURE.md`
§14 fixes.

## `IChannelAdapter` (`COWORK_ZONE.md` §4.2)

```
channel                        -> ChannelName          (property)
capabilities()                 -> frozenset[ChannelCapability]
normalize_inbound(raw_payload) -> Result[InboundMessage]
send_message(request)          -> Result[SendReceipt]
fetch_thread(thread_id, limit) -> Result[list[ChannelMessage]]
health_check()                 -> Result[HealthReport]
```

**`publish_media()` is deliberately absent**, and `PublicationReceipt`
with it. §4.2 lists the method, but content publishing is
`GraphApiPublishAdapter`'s surface and arrives in §18's Phase 4.
Declaring it now would leave every adapter either implementing it as an
error or inheriting a stub — unused surface area that reads as
capability.

**`capabilities()` and `normalize_inbound()` are synchronous.** §4.2
requires capability be checkable "at plan time", which means an agent
consults it while deciding what to do, before any I/O is acceptable.
`normalize_inbound` performs no I/O either — it is a pure transformation
of a payload the caller already holds — and marking it `async` would
advertise I/O that never happens, inviting an implementation to add some.
It also takes the vendor's update object rather than an HTTP request, so
the same normalizer serves long polling now and a webhook receiver later.

**Capability sets are narrower than the vendors are.** A capability is a
promise the manager can keep today, not an inventory of what the API
could do. `SEND_MEDIA` is declared by no adapter in Phase 1 because
`SendRequest` carries text only.

**Adapters do not implement `IManager`.** They have no lifecycle of their
own; the composition root constructs them and closes any HTTP client it
created.

## `ICredentialResolver` (`COWORK_ZONE.md` §14)

```
resolve(name) -> Result[ResolvedCredential]
```

The seam §14's "adapters receive short-lived resolved credentials, never
read env directly" describes. Without it an adapter's only way to receive
a credential is to import the secret store, which is the coupling the
rule exists to prevent. Implementations: `KeychainCredentialResolver`
over the OS keychain, and `StaticCredentialResolver` over an injected
mapping.

`ResolvedCredential` suppresses its generated `repr`: these objects reach
tracebacks, `logger.exception` output and debugger frames. See
`SECURITY.md` §6b for why `expires_at` is `None` for this phase's
credentials, stated rather than implied.

---

# 17e. Autonomy and Guardrail Interfaces

Phase 2a implements `IAutonomyPolicy` and `IGuardrail`, which Phase 0
declared as interfaces only, and changes three existing contracts.

## `IAutonomyPolicy` — implemented

`AutonomyPolicyService` (`backend/services/autonomy/`). §3.4's "pure
function over policy rows — deterministic, unit-testable, never an LLM
call", taken literally: no provider is imported and none should be, since
a model deciding how much a model may do unsupervised is not a safety
control.

**The design invariant: nothing can raise a level.** The service starts
from §7.2's table and applies only floors. That is what makes it
reviewable — to convince yourself it cannot over-permit you do not have
to trace rule ordering, only check that every rule lowers.

`ActionContext` gains `conversation_kind`, which §4.3's field list does
not have. §7.2 gives groups their own row (L0), and the tier of the
person who spoke cannot express that: a Tier A contact writing in a group
is still a group.

`RiskFlag` is new — a closed enum of what a guardrail pass observed, in
the vocabulary the policy reads. Closed rather than free-form because a
typo in a flag name would silently mean "nothing was found", which is the
one wrong answer that looks exactly like the right one. An unrecognised
flag is ignored rather than raising: a guardrail that could crash the
policy by emitting a new name would be a way to bypass the policy, and
ignoring is safe precisely because every flag can only lower a level.

`PeerTier` carries `UNKNOWN` as a real answer rather than a missing one,
for the reason `DATABASE.md` §17d gives.

## `IGuardrail` — implemented, with a widened candidate

Eight of §8's ten guards. `BrandVoiceGuard` and `PlatformPolicyGuard`
compare against Instagram artefacts and arrive with Phase 4.

`check(candidate)` takes a `GuardrailCandidate` rather than a string.
§4.4 does not say what a candidate is, and a bare string cannot work:
`DuplicateGuard` and `QuotaGuard` are defined over history, and a guard
that fetched its own context would have to know where history lives.

`applies_to()` is added. A guard declares which direction it reads, for
the same reason `IChannelAdapter` declares capabilities — a pipeline that
guessed would eventually guess wrong silently. Running the wrong guard on
the wrong side is worse than not running it: scanning an inbound message
for the owner's secrets flags the peer's own data, and scanning a draft
for injection flags the model quoting the peer.

`GuardrailResult` gains `flag`, which is what connects §8 to §7.3.
Several §8 rows do not block on failure, they demote — and a demotion is
the policy's decision, not the guardrail's.

**Fail-closed is the runner's obligation, not each guard's.** If every
guard had to be individually defensive, §8's "never pass on error" would
hold only as long as every future guard remembered to be.

## `ICoworkZone.kill(reason)` — added

§4.1's method set does not list it. §7.3 point 6 requires the switch, and
a control only the repository could reach would be a control nothing
could invoke. Deliberately one-way — there is no `revive()` — and
deliberately idempotent, because a control that errors when already
engaged makes a panicked second press look like a failure.

## `ICoworkZone.claim_task` — gains `task_types`

§4.1 writes the method without it, and Phases 0 and 1 shipped without it
because their agents were interchangeable stand-ins. §21.2's defence of
this component ("a dispatcher over a fixed ownership table") requires a
typed task to reach the agent that owns that domain; without the
restriction the first idle worker wins, which for a `TG_REPLY` claimed by
an observer means the reply silently never happens.

## `LLMResponse` — gains `model` and `provider`

§7.3 point 9 requires every autonomous outbound to record both, and there
was no way for a caller to learn either: the model id is a module-private
constant inside each provider, and asking the agent to name it would put
a provider detail in the layer `MODEL_PROVIDER.md` §19 keeps
provider-agnostic. Defaulted, so the change is additive.

## There is no AI Manager, and none was built

`COWORK_ZONE.md` §6.x writes `AIManager.generate(...)`. No such component
exists in this codebase and Phase 2a did not invent one — that would be a
whole subsystem nobody asked for. §4.5's actual requirement ("All LLM
traffic goes through the... provider abstraction — never a provider SDK")
is met by injecting `ILLMProvider`, which is the precedent
`backend/agents/general.py` already set. Recorded in `COWORK_ZONE.md`
§25.

---

# 17f. Phase 2b Contract Changes

## `IChannelAdapter` gains `edit_message` and `delete_message`

Phase 1 declared `EDIT_MESSAGE` and `DELETE_MESSAGE` as capabilities with
no methods behind them, contradicting the rule written in the same
commit: a capability is a promise the manager can keep today, not an
inventory of what the vendor's API could do. Phase 2b keeps the promise
rather than withdrawing the claim (`COWORK_ZONE.md` §26.7).

Both exist for §7.3 point 3's recall. Delete is preferred — it removes
the message rather than annotating it — and edit is the fallback, because
an annotated message is worse for the owner than a vanished one and
better than one that stays as written.

## `TaskResult` gains `awaiting_human`

The worker turns it into `escalate()` rather than `complete()`, so a
draft waiting on the owner shows as `escalated` on the board rather than
`completed` (`COWORK_ZONE.md` §26.2). Expressed as intent rather than as
"call escalate", because an agent should not know which manager method
the worker will reach for.

## `LLMResponse`, `ChannelErrorCode`, and the recall states

`ChannelErrorCode` gains `RECALL_NOT_AVAILABLE`, `RECALL_WINDOW_CLOSED`
and `RECALL_ALREADY_DONE`. Three codes rather than one because they are
three different answers to the owner — see `DATABASE.md` §17e.

## `ChannelManager.send_message(request, recall_seconds=0)`

Zero means never recallable, which is the state a draft the owner
approved should be in: they read it, so there is nothing to undo. Only an
autonomous send passes a non-zero value.

---

# 17g. Buttons and Taps (Phase 2c)

`IChannelAdapter` gains two methods and the channel DTOs gain three
things, all so the owner can answer a draft by tapping rather than by
typing a code back.

```
normalize_callback(raw_payload) -> Result[InboundCallback]
answer_callback(callback_id, text) -> Result[None]
```

**A tap gets its own inbound path, parallel to messages.** It is not a
message: it carries no text, has nothing to record in
`channel_messages`, and must be acknowledged within seconds or the
owner's client shows an error. Routing it through `InboundMessage` would
put a non-message into the thread history that feeds draft prompts —
which is the bug `COWORK_ZONE.md` §27.8 fixed.

`answer_callback` is required rather than optional, and is called even
when the decision is refused: "already decided" is an answer, and an
unanswered callback leaves a spinner.

`MessageButton` carries a label and a short opaque `action` token.
Deliberately not free-form: Telegram caps callback payloads at 64 bytes,
and a payload able to carry a message body would be both truncated and a
route for content to re-enter the system without a guardrail pass.

`SendRequest.buttons` is a flat tuple rather than a keyboard-layout type.
One row of mutually exclusive actions is what a decision card needs, and
a general layout abstraction would be the UI framework this deliberately
is not. An adapter without `INLINE_BUTTONS` ignores them rather than
failing — a message with buttons is still a message.

`InboundMessage.reply_to_message_id` and
`approval_requests.card_message_id` (migration 9) exist for one purpose
between them: a draft can only be named by tapping or replying if
something records which message its card was. It is written after
delivery, since the id does not exist until the vendor accepts the send,
and stays NULL when delivery failed so a tap or reply cannot match a card
nobody can see.

`INLINE_BUTTONS` is declared only by adapters implementing both halves. A
button nobody can answer is worse than no button: the client renders it,
the owner taps, nothing happens.

---

# 18. Version Compatibility

Interface changes must preserve backward compatibility whenever possible.

Breaking changes require

- Interface version increment
- Implementation updates
- Documentation updates

---

# 19. Error Contracts

All interface methods return standardized results.

Success

```
Result<T>
```

Failure

```
ErrorResult
```

Exceptions should be reserved for unexpected failures.

**Implementation** (`backend/core/result.py`, added with the Cowork Zone
skeleton): `Result[T]` is `Ok[T] | ErrorResult`. `ErrorResult` carries a
stable machine-readable `code` that callers and tests may branch on, a
human-readable `message`, and structured `details` — which must never
contain secrets or stack traces, since these values reach API responses
and event payloads (`ERROR_HANDLING.md` §18, `SECURITY.md`).

Used by the Cowork Zone interfaces. Existing interfaces predate it and
continue to raise; new interfaces should prefer it. The distinction it
encodes: an `ErrorResult` is an *expected* failure the caller is meant to
handle (a busy surface, an illegal transition, a paused zone), while
genuine infrastructure faults still raise — a `Result` that can encode
"the database is gone" invites callers to ignore it.

---

# 20. Asynchronous Operations

Long-running operations should support asynchronous execution.

Examples

- Workflow execution
- Knowledge indexing
- Memory synchronization
- Embedding generation

Async behavior must be explicit in the interface.

---

# 21. Testing

Interfaces enable

- Mock implementations
- Fake services
- Integration testing
- Unit testing

Business logic should be tested against interfaces rather than concrete implementations.

---

# 22. Documentation

Every interface must define

- Purpose
- Responsibilities
- Parameters
- Return values
- Errors
- Usage examples

Documentation is part of the contract.

---

# 23. Future Extensions

New implementations may be added without changing existing consumers.

Examples

- New AI providers
- Additional databases
- Alternative workflow engines
- Cloud storage providers
- New event buses

This extensibility is achieved through interface contracts.

---

# 24. Design Rules

Mandatory rules

- Business logic depends only on interfaces.
- Implementations remain interchangeable.
- Interfaces must remain focused.
- Constructors receive dependencies through dependency injection.
- Long-running methods should support asynchronous execution.
- Interface changes require documentation updates.
- Consumers must never depend on implementation details.

---

# 25. Summary

The Interface layer defines stable contracts between every subsystem of the J.A.R.V.I.S AI Operating System.

By enforcing dependency inversion and implementation independence, the architecture remains modular, testable, extensible, and maintainable while allowing infrastructure components to evolve without affecting business logic.
