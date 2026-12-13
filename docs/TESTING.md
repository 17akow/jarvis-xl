# 🧪 TESTING.md

> **Status:** Production
> **Purpose:** Defines the testing strategy, quality assurance process, and verification standards for the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

Testing ensures that every subsystem behaves correctly, remains reliable under failure conditions, and continues to function as the system evolves.

Testing is an integral part of the development lifecycle.

Objectives

- Verify correctness
- Prevent regressions
- Improve reliability
- Validate architecture
- Support continuous delivery

---

# 2. Testing Architecture

```
Developer

↓

Unit Tests

↓

Integration Tests

↓

System Tests

↓

End-to-End Tests

↓

Deployment
```

Every layer must be verified independently before progressing.

---

# 3. Testing Principles

The testing strategy follows

- Test Early
- Test Automatically
- Test Independently
- Repeatable Results
- Isolated Environments
- Continuous Validation

---

# 4. Test Pyramid

```
          E2E Tests
        ─────────────
      Integration Tests
    ─────────────────────
        Unit Tests
────────────────────────────
```

Unit tests should represent the majority of all tests.

---

# 5. Unit Testing

Unit tests verify individual components.

Examples

- Planner logic
- Context Engine
- Memory Manager
- Tool Manager
- Workflow validation

Dependencies should be mocked where appropriate.

---

# 6. Integration Testing

Integration tests verify communication between components.

Examples

- API ↔ Database
- Planner ↔ Workflow Engine
- Memory ↔ Qdrant
- Knowledge ↔ Obsidian
- AI Manager ↔ Provider

Integration tests use real interfaces whenever practical.

---

# 7. System Testing

System tests validate the complete backend.

Examples

- Startup sequence
- Configuration loading
- Authentication
- Workflow execution
- Memory retrieval

The application is tested as a complete system.

---

# 8. End-to-End Testing

E2E tests simulate real user workflows.

Example

```
User

↓

Desktop UI

↓

API

↓

Planner

↓

Workflow

↓

Response
```

All production components participate.

---

# 9. API Testing

Verify

- Endpoints
- Validation
- Authentication
- Authorization
- Error responses
- Response schemas
- Performance

Every public endpoint requires automated tests.

---

# 10. Agent Testing

Every agent should be tested independently.

Verify

- Initialization
- Planning
- Tool usage
- Error handling
- Completion

Agent outputs should be deterministic whenever possible.

---

# 11. Tool Testing

Each tool verifies

- Initialization
- Validation
- Execution
- Cleanup
- Error recovery

Tool permissions must also be tested.

---

# 12. Workflow Testing

Workflow tests include

- Sequential execution
- Parallel execution
- Conditional execution
- Retry logic
- Cancellation
- Rollback

Every workflow path should be validated.

---

# 13. Memory Testing

Memory tests verify

- Storage
- Retrieval
- Ranking
- Compression
- Forgetting
- Reflection

Semantic retrieval quality should be periodically evaluated.

---

# 14. Knowledge Testing

Knowledge tests verify

- Markdown parsing
- Chunking
- Embedding generation
- Indexing
- Search accuracy
- Synchronization

Knowledge integrity must be preserved.

---

# 15. Database Testing

Verify

- Migrations
- Transactions
- Constraints
- Connection recovery
- Performance

Test databases must remain isolated from production.

---

# 16. AI Provider Testing

Verify

- Provider routing
- Failover
- Streaming
- Token counting
- Timeouts
- Retry logic

Mock providers should support offline testing.

---

# 16b. Cowork Zone Testing

`tests/unit/cowork/`, `tests/unit/channels/`, `tests/unit/autonomy/`,
`tests/unit/guardrails/`, `tests/integration/cowork/` and
`tests/integration/autonomy/`, sharing
`tests/fixtures/cowork_harness.py`.

Everything runs against a real Database Manager, real repositories and a
real Event Bus; the only doubles are `EchoAgent`, `ObserverAgent` and
`FakeChannelAdapter` — an agent that does nothing, and a vendor that
cannot be run in a test. Fakes were otherwise avoided deliberately: every
property that matters here is a concurrency or persistence property
(atomic claim, dedupe collapse, TTL locks, an idempotency key winning a
race), and a fake repository lets all of them pass while the real thing
is broken.

Two habits worth copying:

- **Expectations are written as literals, not derived from the code under
  test.** The state machine is asserted over the full status product
  against a transition set written out by hand, and the backoff schedule
  against literal values — a test that recomputes `min(BASE * 2**n, MAX)`
  passes for any implementation of the same wrong formula.
- **Contention is exercised concurrently.** Sequential acquisition passes
  against an implementation with a check-then-act race in it;
  `asyncio.gather` of a dozen claimants does not.

The integration suite proves each `COWORK_ZONE.md` §18 exit criterion end
to end through the real worker loop — Phase 0's, including killing a
worker mid-task and watching another finish its work, and Phase 1's: a
payload becomes a recorded message, a board task, a completed task and a
reply back out; a duplicate delivery yields one task and one send; all
four §9 Channel events reach the stream carrying the originating task's
correlation id.

### Channel layer testing (Phase 1)

**Time is injected, not slept through.** The token bucket takes a clock
and a sleep function, and its tests drive a fake clock that advances on
sleep. Against a real clock the assertions would either take real seconds
or assert nothing; what is under test is the token arithmetic, not the
machine's timer resolution. The load-bearing case is concurrent: three
sends through a one-token bucket must take three seconds, never one.

**The vendor is mocked at the transport, not at the adapter.**
`TelegramBotAdapter` is exercised through `httpx.MockTransport`, so the
real client, real request construction and real response parsing all run.
Only Telegram's HTTP responses are supplied by the test.

**A leak test needs a use test beside it.** Three tests assert the bot
token never appears in an error message; a fourth asserts the token *is*
sent. Without it all three would pass trivially against an adapter that
never used the token at all — which is exactly the bug they caught.

**Fixtures are labelled shapes, not captures.** The Telegram fixtures are
the documented payload shapes, and that is safe here only because the
live suite runs the same normalizer against the real API, so drift fails
somewhere. `ManychatInstagramAdapter` had no such backstop available,
which is why it waits for Phase 3 rather than shipping with fixtures
nobody had checked against a vendor.

### Autonomy and guardrail testing (Phase 2a)

**The guardrail corpus is the non-negotiable suite.** Every guard is
asserted against both halves — the attack it must catch and the benign
message it must not. The benign half is not padding: a guard that blocks
everything passes every adversarial fixture, and the failure it produces
(nothing is ever sent, silently) looks identical to the system working.

**Fail-closed is tested as behaviour, not as plumbing.** The assertion is
"a guard that raises blocks the send", not "the try/except catches" — a
`try`/`except` that caught and then returned `passed=True` would satisfy
the second reading and fail the first.

**The decision matrix is asserted as literals.** Every cell of §7.2, plus
every §7.3 rule that can lower a cell, written out by hand. A test that
asserted the result equals `config.levels[tier]` would pass against an
implementation that returned the configured value and skipped the entire
safety envelope. The boundary cases are pinned deliberately: `>= 90%`,
not `> 90%`, and "never measured" resolving differently from "measured
and fine".

**The invariant is tested directly.** No combination of risk flags may
raise a level above what the table allows — which is the property that
makes the policy reviewable without tracing rule order.

**The exit criteria are proven from observable behaviour.** That an L1
draft never reaches the peer is asserted from the fake adapter's call
log, not from reading the dispatch code; that an L0 group message costs
nothing is asserted from the model double having been called zero times.

### Phase 2b: the boundary is the test

**The recall window is asserted at its closing instant**, not merely
after it. A window that includes its own closing instant is a window one
second longer than configured, and that is where an off-by-one hides.

**"Refused after the window" is asserted as "the vendor was never
called"**, not as "the vendor said no". Telegram would delete the message
for another 48 hours; asserting a refusal from the API would pass against
an implementation with no deadline of its own at all.

**The kill switch's third layer is tested by driving the agent
directly**, because a killed zone refuses to claim — and mid-flight is
exactly the window the worker's checks cannot reach.

**The quota tests assert the effect, not a stored demotion.** §7.3's
demotion is transient, so what matters is that the message did not go out
unattended and that the demotion lifts itself when the window rolls.

**Shadow mode is a mechanism, not a measurement.** The suite proves the
agreement math, the gate and the audit trail against fixtures. "7 days,
≥20 exchanges, ≥90%" is a production condition that begins the day this
ships and cannot be satisfied inside a test run — nothing here should be
read as "a peer has been promoted".

**The live suite covers the vendor assumption, not the agent.** Phase
2b's live test sends a message, recalls it, and then confirms our own
deadline refuses a second attempt — because the one thing fakes cannot
prove is whether Telegram would have allowed the delete anyway. It
deliberately does not drive the agent: re-proving wiring the integration
suite already covers would cost a real model call to learn nothing.

**One live test, gated on a real credential.**
`tests/integration/test_telegram_live.py` satisfies §18's "through one
real channel" — a very convincing fake is not a real channel. It follows
`test_gemini_live.py`'s mechanism: skipped unless the token resolves from
the OS keychain, so a fresh checkout and CI skip it rather than failing.
It sends one message, reads nothing else, and asserts the idempotency
guarantee against the real vendor.

Note on the database: §17 of that document says integration tests run
against Postgres via Docker Compose. This project runs SQLite behind the
Database Manager (see `DATABASE.md` §17b and §18) and the compose stack
is still a placeholder, so these tests exercise the real engine the
application actually ships with.

---

# 17. Security Testing

Security validation includes

- Authentication
- Authorization
- Injection prevention
- Secret masking
- Permission enforcement
- Rate limiting

Critical vulnerabilities block release.

---

# 18. Performance Testing

Performance metrics include

- Response time
- Memory usage
- CPU usage
- Concurrent requests
- Workflow throughput

Performance regressions should trigger investigation.

---

# 19. Load Testing

Load testing verifies system behavior under sustained demand.

Examples

- Multiple conversations
- Concurrent workflows
- Parallel tool execution
- Simultaneous AI requests

The system should degrade gracefully under load.

---

# 20. Failure Testing

Failure scenarios include

- Database outage
- AI provider failure
- Network interruption
- Timeout
- Invalid configuration

Recovery behavior must be verified.

---

# 21. Test Data

Test data should

- Be deterministic
- Avoid production secrets
- Support repeatability
- Be automatically generated where possible

Synthetic data is preferred over real user data.

---

# 22. Continuous Integration

Every code change triggers

- Formatting
- Static analysis
- Unit tests
- Integration tests
- Security checks

A failing pipeline blocks merging.

---

# 23. Code Coverage

Coverage targets

| Layer | Target |
|--------|--------:|
| Business Logic | ≥ 90% |
| Managers | ≥ 90% |
| API | ≥ 85% |
| Infrastructure | ≥ 80% |
| Utilities | ≥ 90% |

Coverage is a metric, not a substitute for good test quality.

---

# 24. Test Environments

Supported environments

- Local
- CI
- Staging

Production is never used for automated testing.

---

# 25. Future Enhancements

Planned improvements

- Chaos Engineering
- Property-Based Testing
- Contract Testing
- Mutation Testing
- Distributed Performance Testing
- AI-assisted Test Generation

The testing architecture should accommodate these capabilities.

---

# 26. Design Rules

Mandatory rules

- Every feature requires automated tests.
- Every bug fix requires a regression test.
- Unit tests must remain isolated.
- Integration tests validate component interactions.
- E2E tests validate critical user workflows.
- Failing tests block deployment.
- Test code follows the same quality standards as production code.

---

# 27. Summary

The Testing System ensures the reliability, stability, and maintainability of the J.A.R.V.I.S AI Operating System through a layered testing strategy.

By combining unit, integration, system, end-to-end, security, performance, and failure testing, the architecture minimizes regressions and provides confidence that every subsystem behaves correctly in both normal and adverse conditions.