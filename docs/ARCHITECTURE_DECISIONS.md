# 🏛️ ARCHITECTURE_DECISIONS.md

> **Status:** Living Document
> **Purpose:** Records significant architectural decisions (Architecture Decision Records - ADRs) made throughout the development of the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

Architecture Decision Records (ADRs) document important technical decisions, their rationale, alternatives considered, and long-term consequences.

ADRs help future developers understand

- Why a decision was made
- What alternatives existed
- Trade-offs
- Expected impact
- Future considerations

Architecture should evolve intentionally rather than accidentally.

---

# 2. ADR Lifecycle

```
Proposal

↓

Discussion

↓

Review

↓

Accepted

↓

Implemented

↓

Deprecated (Optional)

↓

Superseded (Optional)
```

Every significant architectural change follows this lifecycle.

---

# 3. ADR Template

Every ADR contains

- ADR Number
- Title
- Status
- Date
- Context
- Decision
- Alternatives
- Consequences
- References

---

# 4. ADR Status

Possible states

- Proposed
- Accepted
- Rejected
- Deprecated
- Superseded

Only Accepted ADRs represent the official architecture.

---

# ADR-001

## Title

Manager-Based Architecture

### Status

Accepted

### Context

The system contains multiple complex subsystems that require independent lifecycle management.

### Decision

Adopt a Manager-based architecture.

Examples

- Memory Manager
- Tool Manager
- AI Manager
- Workflow Manager
- Conversation Manager
- Configuration Manager

### Alternatives

- Monolithic service layer
- Global singleton architecture

### Consequences

Advantages

- Low coupling
- High maintainability
- Clear ownership
- Easier testing

Trade-offs

- More files
- Additional interfaces

---

# ADR-002

## Title

Planner-Centric Agent Coordination

### Status

Accepted

### Context

Multiple specialized agents require centralized orchestration.

### Decision

Planner Agent owns orchestration.

Agents never coordinate directly.

### Alternatives

- Peer-to-peer communication
- Fully decentralized agents

### Consequences

Advantages

- Predictable execution
- Easier debugging
- Better observability

Trade-offs

- Planner becomes a critical component.

---

# ADR-003

## Title

Provider Abstraction

### Status

Accepted

### Context

AI providers evolve rapidly.

### Decision

All model interaction occurs through

AI Manager

↓

Provider Interface

↓

Specific Provider

### Alternatives

- Direct Gemini calls
- Provider-specific logic

### Consequences

Advantages

- Provider independence
- Easier migration
- Cleaner architecture

---

# ADR-004

## Title

Obsidian as Knowledge Source

### Status

Accepted

### Context

Knowledge should remain human-readable.

### Decision

Obsidian Markdown files are the canonical knowledge source.

Qdrant stores embeddings only.

### Alternatives

- Knowledge inside vector database
- SQL-only storage

### Consequences

Advantages

- Human editable
- Git friendly
- Portable

---

# ADR-005

## Title

Qdrant for Semantic Memory

### Status

Accepted

### Context

Long-term semantic retrieval requires vector search.

### Decision

Qdrant stores embeddings.

Metadata remains inside PostgreSQL.

### Alternatives

- FAISS
- Chroma
- Elasticsearch

### Consequences

Advantages

- Fast retrieval
- Scalable
- Rich filtering

---

# ADR-006

## Title

Event-Driven Architecture

### Status

Accepted

### Context

Subsystems should remain loosely coupled.

### Decision

Subsystems communicate using the Event Bus whenever asynchronous communication is appropriate.

### Alternatives

- Direct manager calls
- Global callbacks

### Consequences

Advantages

- Loose coupling
- Scalability
- Easier extension

Trade-offs

- Increased debugging complexity

---

# ADR-007

## Title

Workflow Automation through n8n

### Status

Accepted

### Context

Business automation should remain configurable.

### Decision

Use n8n through the Workflow Manager.

The rest of the application never communicates with n8n directly.

### Alternatives

- Custom workflow engine
- Embedded automation logic

### Consequences

Advantages

- Mature ecosystem
- Visual workflows
- Easy maintenance

---

# ADR-008

## Title

Desktop Application using Tauri

### Status

Accepted

### Context

The application requires desktop integration with low resource usage.

### Decision

Use Tauri.

### Alternatives

- Electron
- Native UI

### Consequences

Advantages

- Small binaries
- Better memory usage
- Strong security model

---

# ADR-009

## Title

FastAPI Backend

### Status

Accepted

### Context

Backend services require asynchronous APIs and WebSockets.

### Decision

Use FastAPI.

### Alternatives

- Flask
- Django
- Express.js

### Consequences

Advantages

- Async-first
- Automatic OpenAPI
- High performance

---

# ADR-010

## Title

Plugin-Based Extensibility

### Status

Accepted

### Context

Future capabilities should be added without modifying the core application.

### Decision

Support a Plugin System managed through the Plugin Manager.

### Alternatives

- Direct code modifications
- Hardcoded integrations

### Consequences

Advantages

- Extensible platform
- Safer updates
- Community ecosystem

---

# 5. When to Create a New ADR

Create an ADR when changing

- Architecture
- Storage
- Communication
- AI Providers
- Frameworks
- Security model
- Deployment model
- Core design patterns

Minor implementation details do not require ADRs.

---

# 6. Review Process

Every proposed ADR should

- Be technically reviewed
- Discuss alternatives
- Identify risks
- Evaluate long-term impact

Architecture decisions should never be made casually.

---

# 7. Superseding ADRs

If an existing decision becomes obsolete

```
ADR-003

↓

Superseded

↓

ADR-011
```

Historical ADRs remain in the repository.

---

# 8. Design Rules

Mandatory rules

- Every major architectural decision requires an ADR.
- Accepted ADRs define the official architecture.
- ADRs are immutable after acceptance except for status updates.
- Alternatives must always be documented.
- Consequences must include both advantages and trade-offs.
- Superseded ADRs are never deleted.

---

# 9. Summary

Architecture Decision Records preserve the reasoning behind the evolution of the J.A.R.V.I.S AI Operating System.

By documenting context, alternatives, decisions, and consequences, ADRs provide a reliable historical record that supports maintainability, onboarding, and long-term architectural consistency.