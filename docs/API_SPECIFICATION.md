# 🌐 API_SPECIFICATION.md

> **Status:** Production
> **Purpose:** Defines the REST API specification for the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

The Backend API exposes every service used by the Desktop Application.

The API is implemented using FastAPI.

Objectives

- Consistent endpoints
- Versioned APIs
- Predictable responses
- Authentication
- Streaming support
- OpenAPI compatibility

---

# 2. API Architecture

```
Desktop UI

↓

FastAPI

↓

API Layer

↓

Managers

↓

Infrastructure
```

The API never communicates directly with databases.

---

# 3. API Principles

Every endpoint must follow these principles.

- RESTful
- Stateless
- Versioned
- Typed
- Documented
- Secure

---

# 4. Base URL

```
/api/v1/
```

Future breaking changes require a new version.

Example

```
/api/v2/
```

---

# 5. Authentication

Supported Methods

- Bearer Token
- API Key
- OAuth (Future)

Protected endpoints require authentication.

---

# 6. Response Format

Success

```json
{
  "success": true,
  "data": {},
  "metadata": {},
  "message": null
}
```

Failure

```json
{
  "success": false,
  "error": {
    "code": "NOT_FOUND",
    "message": "Conversation not found."
  }
}
```

---

# 7. Health Endpoints

```
GET /health
```

Returns

- API status
- Database status
- Redis status
- Qdrant status
- AI Provider status

---

# 8. Conversation Endpoints

Create Conversation

```
POST /conversations
```

List Conversations

```
GET /conversations
```

Get Conversation

```
GET /conversations/{id}
```

Delete Conversation

```
DELETE /conversations/{id}
```

---

# 9. Message Endpoints

Send Message

```
POST /messages
```

Stream Response

```
POST /messages/stream
```

Get History

```
GET /messages/{conversation_id}
```

---

# 10. Agent Endpoints

List Agents

```
GET /agents
```

Run Agent

```
POST /agents/{name}
```

Get Agent Status

```
GET /agents/{name}/status
```

---

# 11. Workflow Endpoints

Create Workflow

```
POST /workflows
```

Run Workflow

```
POST /workflows/{id}/run
```

Workflow Status

```
GET /workflows/{id}
```

Cancel Workflow

```
POST /workflows/{id}/cancel
```

---

# 12. Memory Endpoints

Search Memory

```
POST /memory/search
```

Store Memory

```
POST /memory
```

Delete Memory

```
DELETE /memory/{id}
```

---

# 13. Knowledge Endpoints

Search Knowledge

```
POST /knowledge/search
```

Reindex Knowledge

```
POST /knowledge/reindex
```

Knowledge Status

```
GET /knowledge/status
```

---

# 14. Tool Endpoints

List Tools

```
GET /tools
```

Execute Tool

```
POST /tools/{tool}
```

Tool Status

```
GET /tools/{tool}/status
```

---

# 15. Settings Endpoints

Get Settings

```
GET /settings
```

Update Settings

```
PUT /settings
```

---

# 16. Model Endpoints

Available Models

```
GET /models
```

Switch Provider

```
POST /models/provider
```

Switch Model

```
POST /models/select
```

---

# 16b. Cowork Zone Endpoints

Read-only observation surface for the Cowork Zone (`COWORK_ZONE.md` §15).

```
GET /api/v1/cowork/zones
GET /api/v1/cowork/zones/{zone_id}/status
GET /api/v1/cowork/zones/{zone_id}/tasks?status=&limit=
GET /api/v1/cowork/channels                      (Phase 1)
```

All return the standard `ApiResponse` envelope (§6). An unknown
`zone_id` returns 404; an unrecognised `status` filter returns 422 naming
the legal values.

`GET /api/v1/cowork/channels` serves each registered adapter's declared
capabilities alongside its current health. The two answer one question —
what can this channel do right now — and a capability set without health
beside it says what an adapter promises without saying whether it can
keep the promise. The route is registered only when a channel is enabled
in configuration.

**Still read-only through Phase 1.** §15's panel also specifies an
approval inbox, a kill switch, an autonomy console and
drag-to-reschedule. Each is a command surface whose machinery does not
exist yet, and no route was added for a command the backend cannot
honour. There is deliberately no send-a-message endpoint either: an HTTP
route that posts to a real person's Telegram is a human-in-the-loop
control surface, and §15's approval inbox is the design for that.

**Task payloads are never returned.** A task payload is arbitrary
caller-supplied data, so the task representation carries identifiers,
status, lease and attempt counters only. That is enough to render a board
and to trace a task by `correlation_id` (`COWORK_ZONE.md` §9, §14). From
Phase 1 the payloads themselves also hold no message text — the channel
layer puts ids on the board and leaves bodies in `channel_messages` — so
this is now belt and braces rather than the only protection.

---

# 17. WebSocket API

Endpoint

```
/ws
```

Used For

- Streaming responses
- Live workflow updates
- Agent progress

### `/ws/cowork`

A live, read-only stream of zone events for the Cowork Zone panel's
timeline (`COWORK_ZONE.md` §15). Server-to-client only; the endpoint
accepts no commands.

It subscribes to `ZONE_STREAM_PATTERNS` — `cowork.*` and, from Phase 1,
`channel.*`. Two patterns rather than one because the bus matches a
single trailing `*` and these are sibling roots; later phases add
`content.*` and governance events to the same tuple.

Each frame mirrors the `Event` envelope (`EVENT_SYSTEM.md` §8) as
`{"type": "cowork_event", event_id, event_type, timestamp, source,
correlation_id, trace_id, version, payload}`.

Clients must ignore message types they do not recognise: later phases add
`content.*` and governance events to this same stream, and a client built
today must keep working.

Channel event payloads carry ids only — channel, thread id, message id,
peer id — never message text. Inbound text is a peer's private message
and attacker-controllable data, and this frame reaches every open browser
tab (`EVENT_SYSTEM.md` §15b, `SECURITY.md` §6b).

Events are queued per connection and dropped oldest-first if a client
cannot keep up. A subscriber that blocked on a socket write would make
every publisher wait on the slowest connected browser, and publishing
happens inside board state transitions. The board remains the state of
record; a client that missed frames re-fetches it.
- Notifications
- System events

---

# 18. Status Codes

| Code | Meaning |
|-------|---------|
|200|Success|
|201|Created|
|400|Bad Request|
|401|Unauthorized|
|403|Forbidden|
|404|Not Found|
|409|Conflict|
|422|Validation Error|
|429|Rate Limit|
|500|Internal Error|
|503|Unavailable|

---

# 19. Error Codes

Examples

- INVALID_REQUEST
- VALIDATION_ERROR
- AUTH_REQUIRED
- PERMISSION_DENIED
- RESOURCE_NOT_FOUND
- TIMEOUT
- PROVIDER_ERROR
- INTERNAL_ERROR

---

# 20. Pagination

Collection endpoints support pagination.

Parameters

```
page

limit

sort

order
```

---

# 21. Filtering

Supported Parameters

```
status

created_after

created_before

tag

search
```

---

# 22. Rate Limiting

Limits may apply to

- AI Requests
- Search
- Workflow Execution
- Authentication

Responses include rate-limit headers.

---

# 23. API Security

Requirements

- HTTPS
- Authentication
- Input Validation
- Output Sanitization
- Rate Limiting
- Audit Logging

---

# 24. Versioning

Breaking changes require

```
/api/v2/
```

Non-breaking changes remain within the current version.

---

# 25. Design Rules

- All endpoints must be typed.
- Every endpoint must return standardized responses.
- Validation errors use HTTP 422.
- Sensitive information must never be returned.
- APIs must be documented through OpenAPI.

---

# 26. Summary

The API Specification defines a consistent, secure, and versioned interface between the Desktop Application and the backend services.

It ensures predictable communication, standardized responses, robust validation, and long-term maintainability while supporting future expansion of the J.A.R.V.I.S AI Operating System.