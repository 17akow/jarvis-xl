# 📂 DOCUMENTATION_INDEX.md

> **Status:** Production
> **Purpose:** Defines the documentation structure of the J.A.R.V.I.S AI Operating System.

---

# Documentation Hierarchy

```
docs/
│
├── ARCHITECTURE.md
├── SYSTEM_DESIGN.md
├── AGENTS.md
├── TOOLS.md
├── PROJECT_RULES.md
│
├── API_SPECIFICATION.md
├── DATABASE.md
├── MEMORY.md
├── KNOWLEDGE_SYSTEM.md
├── WORKFLOW_ENGINE.md
├── COWORK_ZONE.md
├── CONTEXT_ENGINE.md
├── MODEL_PROVIDER.md
│
├── EVENT_SYSTEM.md
├── INTERFACES.md
├── SECURITY.md
├── CONFIGURATION.md
├── ERROR_HANDLING.md
├── LOGGING.md
├── TESTING.md
├── CODING_STANDARDS.md
├── TECH_STACK.md
├── PROMPTING_GUIDE.md
├── SELF_IMPROVEMENT.md
└── README.md
```

---

# Document Responsibilities

## README.md

Project introduction.

Contains

- Overview
- Features
- Installation
- Quick Start
- Documentation Links

---

## ARCHITECTURE.md

Defines the complete system architecture.

Contains

- Layers
- Managers
- Agents
- Infrastructure
- Communication

---

## SYSTEM_DESIGN.md

Defines runtime behavior.

Contains

- Startup
- Shutdown
- Lifecycle
- Runtime
- Monitoring

---

## AGENTS.md

Defines every AI agent.

Contains

- Responsibilities
- Lifecycle
- Permissions
- Communication

---

## TOOLS.md

Defines every executable tool.

Contains

- Tool Manager
- Tool Lifecycle
- Permissions
- Execution Rules

---

## PROJECT_RULES.md

Defines mandatory engineering standards.

Contains

- Coding Rules
- Architecture Rules
- Security Rules
- Development Rules

---

## MEMORY.md

Defines the complete memory subsystem.

Contains

- Memory Types
- Storage
- Retrieval
- Reflection
- Experience Memory

---

## KNOWLEDGE_SYSTEM.md

Defines the knowledge pipeline.

Contains

- Obsidian
- Markdown Parser
- Chunk Engine
- Embeddings
- Qdrant
- Context Retrieval

---

## COWORK_ZONE.md

Defines the Cowork Zone: a bounded, long-running multi-agent workspace
for externally-triggered and scheduled work on external surfaces.

Contains

- Cowork Manager and Channel Manager
- Zone Board, leases and surface locking
- Autonomy model and guardrail pipeline
- Rollout phases
- §23 and §25 corrections: where this document is wrong or has been
  overtaken by what was actually built — read them before trusting §4.1,
  §4.2, §4.4, §6.5, §7.2, §7.3, §10, §14 or §21.2
- §24: why Phase 2 ships as 2a and 2b

---

## WORKFLOW_ENGINE.md

Defines automation architecture.

Contains

- Workflow Manager
- Workflow Engine
- Execution Adapter
- n8n Integration

---

## CONTEXT_ENGINE.md

Defines prompt construction.

Contains

- Context Ranking
- Retrieval
- Compression
- Prompt Assembly

---

## DATABASE.md

Defines persistent storage.

Contains

- PostgreSQL
- Redis
- Qdrant
- Schemas
- Relationships

---

## API_SPECIFICATION.md

Defines backend APIs.

Contains

- Endpoints
- Requests
- Responses
- Authentication
- Errors

---

## EVENT_SYSTEM.md

Defines the event bus.

Contains

- Events
- Publishers
- Subscribers
- Event Flow

---

## INTERFACES.md

Defines shared interfaces.

Contains

- BaseAgent
- BaseManager
- BaseTool
- BaseWorkflow

---

## SECURITY.md

Defines security architecture.

Contains

- Authentication
- Authorization
- Encryption
- Secrets
- Sandboxing

---

## CONFIGURATION.md

Defines configuration management.

Contains

- Environment Variables
- Config Files
- Secrets
- Feature Flags

---

## ERROR_HANDLING.md

Defines failure strategy.

Contains

- Retry Policies
- Recovery
- Logging
- Error Categories

---

## LOGGING.md

Defines logging standards.

Contains

- Log Levels
- Structured Logging
- Audit Logs
- Metrics

---

## TESTING.md

Defines testing strategy.

Contains

- Unit Tests
- Integration Tests
- E2E Tests
- Coverage

---

## CODING_STANDARDS.md

Defines code quality rules.

Contains

- Naming
- Formatting
- Type Hints
- Documentation
- Best Practices

---

## MODEL_PROVIDER.md

Defines AI provider abstraction.

Contains

- Gemini
- OpenAI
- Anthropic
- Ollama
- Provider Interface

---

## PROMPTING_GUIDE.md

Defines prompt engineering standards.

Contains

- System Prompts
- Agent Prompts
- Context Rules
- Output Formatting

---

## SELF_IMPROVEMENT.md

Defines continuous learning.

Contains

- Reflection
- Experience Memory
- Performance Analysis
- Improvement Cycle

---

## TECH_STACK.md

Defines all technologies.

Contains

- Frontend
- Backend
- AI
- Database
- Infrastructure

---

# Documentation Rules

Every document must:

- Have a single responsibility.
- Avoid duplicating other documents.
- Cross-reference related documents where appropriate.
- Be updated whenever the implementation changes.
- Remain implementation-agnostic unless explicitly intended as a technical specification.

---

# Summary

The documentation is organized into independent, focused specifications. Together they describe the complete architecture, runtime behavior, engineering standards, infrastructure, and implementation guidelines for the J.A.R.V.I.S AI Operating System.