# 🏛 ARCHITECTURE

> **Status:** Production
> **Purpose:** Defines the complete system architecture of the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

J.A.R.V.I.S is a desktop AI Operating System built around a modular, event-driven, multi-agent architecture.

Instead of a single monolithic AI, the system separates responsibilities into specialized managers, agents, services, and infrastructure components.

Every subsystem has one responsibility.

The architecture is designed to be:

- Modular
- Extensible
- Scalable
- Fault Tolerant
- AI-First
- Secure
- Maintainable

---

# 2. Core Principles

The architecture follows several design principles.

## Single Responsibility

Every component has one responsibility only.

Examples:

- Memory Manager manages memory.
- Knowledge Manager manages knowledge.
- Workflow Manager manages workflows.

---

## Separation of Concerns

Business logic never mixes with infrastructure.

Examples:

- AI does not directly access PostgreSQL.
- AI does not directly execute Docker.
- AI does not directly call n8n.

Everything goes through Managers.

---

## Event Driven

Components communicate through events whenever possible.

Example

User Request

↓

Conversation Manager

↓

Planner

↓

Agent

↓

Manager

↓

Infrastructure

---

## Provider Independent

LLMs are replaceable.

Supported providers include:

- Gemini
- OpenAI
- Anthropic
- Ollama

Changing providers must not affect business logic.

---

## Knowledge First

Documentation is the permanent source of truth.

Knowledge is stored inside Obsidian.

Vector embeddings are stored inside Qdrant.

---

## AI First

The AI makes decisions.

Infrastructure performs execution.

---

# 3. High-Level Architecture

```

┌───────────────────────────────┐
│             User              │
└──────────────┬────────────────┘
│
▼
Desktop UI / Voice
│
▼
Conversation Manager
│
▼
Intent Classifier
│
▼
Planner Agent
│
▼
Agent Orchestrator
│
├────────────────────────────────────────────┐
│ │ │ │ │
▼ ▼ ▼ ▼ ▼
Memory Knowledge Workflow Tool Context
Manager Manager Manager Manager Engine
│ │ │ │
▼ ▼ ▼ ▼
Database Knowledge Workflow Local
Manager System Engine Tools

```

---

# 4. Layered Architecture

The application is divided into layers.

```

Presentation

↓

Conversation

↓

Planning

↓

Agents

↓

Managers

↓

Infrastructure

↓

Storage

```

Each layer only communicates with the layer below it.

---

# 5. Presentation Layer

Responsible for user interaction.

Components

- React UI
- Tauri Desktop
- Voice Interface
- Notifications
- Settings

Responsibilities

- Receive input
- Display output
- Voice interaction
- Streaming responses

This layer contains no AI logic.

---

# 6. Conversation Layer

Responsible for understanding the user.

Components

- Conversation Manager
- Session Manager
- Intent Classifier

Responsibilities

- Session tracking
- Context collection
- Intent detection
- Conversation history
- Prompt preparation

Output

A structured request sent to the Planner.

---

# 7. Planning Layer

The Planner Agent is the brain of the system.

Responsibilities

- Understand goals
- Break tasks into subtasks
- Choose agents
- Select workflows
- Estimate execution order
- Handle failures

The planner never executes tools.

It only creates execution plans.

---

# 8. Agent Layer

Agents specialize in one domain.

Current agents

- Conversation Agent
- Coding Agent
- Browser Agent
- Research Agent
- Vision Agent
- Memory Agent
- Knowledge Agent
- Automation Agent
- System Agent

Agents never communicate directly.

All communication passes through the Agent Orchestrator.

---

# 9. Agent Orchestrator

The Agent Orchestrator coordinates all agents.

Responsibilities

- Route requests
- Resolve dependencies
- Execute tasks
- Collect outputs
- Retry failed tasks
- Merge results

The orchestrator is the only component allowed to coordinate agents.

---

# 10. Memory Architecture

Memory is managed through the Memory Manager.

Memory Types

- Working Memory
- Conversation Memory
- Semantic Memory
- Episodic Memory
- Experience Memory
- Reflection Memory

Working Memory

Temporary.

Exists only during execution.

Conversation Memory

Stores dialogue history.

Semantic Memory

Stores learned knowledge.

Episodic Memory

Stores experiences.

Reflection Memory

Stores self-improvement results.

Experience Memory

Stores successful strategies.

---

# 11. Knowledge Architecture

Knowledge is separated from Memory.

Architecture

Knowledge Manager

↓

Knowledge System

↓

Markdown Parser

↓

Chunk Engine

↓

Embedding Service

↓

Qdrant

↓

Context Builder

↓

LLM

Source of Truth

Obsidian Vault

Important Rules

- Obsidian always contains original documents.
- Qdrant stores only embeddings.
- AI never edits embeddings directly.
- Every document has metadata.
- Knowledge retrieval is semantic.

---

# 12. Workflow Architecture

Automation is independent from AI reasoning.

Planner Agent

↓

Workflow Manager

↓

Workflow Engine

↓

Execution Adapter

↓

n8n

Planner

Creates workflow.

Workflow Manager

Validates workflow.

Workflow Engine

Executes workflow.

Execution Adapter

Translates workflow into n8n.

n8n

Runs automation.

AI never talks directly to n8n.

---

# 13. Tool Architecture

Tools perform actions.

Examples

- Browser
- Filesystem
- Terminal
- Vision
- Git
- GitHub
- Docker
- Email
- Calendar
- Search

Tools contain zero planning logic.

They only execute commands.

---

# 14. Manager Layer

Managers isolate business logic from infrastructure.

Managers

- Memory Manager
- Knowledge Manager
- Workflow Manager
- Tool Manager
- Event Manager
- Configuration Manager
- Database Manager
- Security Manager

Managers expose clean APIs.

Agents never access infrastructure directly.

---

# 15. Infrastructure Layer

Infrastructure services include

- PostgreSQL
- Redis
- Qdrant
- Docker
- n8n
- Obsidian
- FastAPI

Infrastructure never contains business logic.

---

# 16. Storage Layer

Different storage engines have different responsibilities.

## PostgreSQL

Stores

- Users
- Sessions
- Settings
- Tasks
- Logs

---

## Redis

Stores

- Cache
- Temporary Context
- Queues
- Sessions

---

## Qdrant

Stores

- Embeddings
- Semantic Search Index
- Vector Database

---

## Obsidian

Stores

- Documentation
- Research
- Notes
- Knowledge Base

Obsidian is always the Source of Truth.

---

# 17. Communication Rules

Allowed

Planner

↓

Agent

↓

Manager

↓

Infrastructure

Not Allowed

Agent → Agent

Agent → Database

Agent → Docker

Agent → n8n

Planner → Database

Everything passes through Managers.

---

# 18. Event Flow

The system is event-driven.

Components communicate through events instead of tightly coupled calls whenever possible.

Example Event Flow

User Request

↓

Conversation Manager

↓

Planner Agent

↓

Agent Orchestrator

↓

Manager

↓

Infrastructure

↓

Result Event

↓

UI

Common Events

- UserMessageReceived
- IntentDetected
- PlanCreated
- AgentStarted
- AgentCompleted
- WorkflowStarted
- WorkflowCompleted
- ToolExecuted
- KnowledgeRetrieved
- MemoryUpdated
- ErrorOccurred

---

# 19. Request Lifecycle

Every request follows the same lifecycle.

```
User

↓

Conversation Manager

↓

Intent Classifier

↓

Planner

↓

Agent Orchestrator

↓

Specialized Agent

↓

Manager

↓

Infrastructure

↓

Response

↓

UI
```

No component skips this lifecycle.

---

# 20. Knowledge Flow

Knowledge retrieval follows this pipeline.

```
User Request

↓

Knowledge Manager

↓

Obsidian Metadata

↓

Markdown Parser

↓

Chunk Engine

↓

Embedding Search

↓

Qdrant

↓

Relevant Chunks

↓

Context Builder

↓

LLM
```

### Knowledge Rules

- Obsidian always stores original documents.
- Embeddings are regenerated when documents change.
- Qdrant is never edited manually.
- Context Builder filters irrelevant chunks.
- Duplicate knowledge is avoided.

---

# 21. Memory Flow

Memory creation pipeline

```
Conversation

↓

Memory Manager

↓

Memory Classifier

↓

Working Memory

↓

Semantic Memory

↓

Experience Memory

↓

Database
```

Not every conversation becomes permanent memory.

The Memory Manager determines what should be stored.

---

# 22. Workflow Flow

Workflow execution pipeline

```
Planner

↓

Workflow Manager

↓

Workflow Validation

↓

Workflow Engine

↓

Execution Adapter

↓

n8n

↓

Execution Result

↓

Planner

↓

User
```

AI decides.

Workflow Engine coordinates.

n8n performs automation.

---

# 23. Tool Execution Flow

```
Planner

↓

Agent

↓

Tool Manager

↓

Tool Validation

↓

Tool Execution

↓

Result

↓

Agent

↓

Planner
```

Tools never make decisions.

Tools only perform actions.

---

# 24. Data Flow

Application Data

↓

Managers

↓

Database Manager

↓

PostgreSQL

Cache Data

↓

Redis

Knowledge Data

↓

Obsidian

↓

Qdrant

Automation Data

↓

Workflow Engine

↓

n8n

Temporary execution state must never be written directly into permanent storage.

---

# 25. Context Engine

The Context Engine prepares optimized context before every LLM request.

Responsibilities

- Retrieve memories
- Retrieve knowledge
- Remove duplicates
- Rank relevance
- Trim oversized context
- Assemble final prompt

Priority

1. Current Conversation
2. Working Memory
3. Semantic Memory
4. Knowledge Base
5. External Search

---

# 26. Security Boundaries

Every layer has security boundaries.

AI Layer

Cannot

- Execute SQL
- Access filesystem directly
- Execute Docker
- Call external APIs directly

Managers

Validate every request before execution.

Infrastructure

Never trusts AI output without validation.

---

# 27. Error Recovery

Failures should never crash the system.

Recovery Strategy

1. Detect error
2. Log error
3. Retry if safe
4. Rollback if required
5. Notify Planner
6. Return user-friendly message

Retries use exponential backoff.

Critical failures trigger alerts.

---

# 28. Scalability

The architecture supports horizontal scaling.

Scalable Components

- FastAPI
- PostgreSQL
- Redis
- Qdrant
- n8n Workers
- LLM Providers

Agents are stateless whenever possible.

State is stored in dedicated storage systems.

---

# 29. Deployment Architecture

```
                User
                  │
                  ▼
         Tauri Desktop App
                  │
                  ▼
             FastAPI Backend
                  │
     ┌────────────┼────────────┐
     ▼            ▼            ▼
Redis Cache   PostgreSQL    Qdrant
     │                         │
     ▼                         ▼
 Session Cache          Vector Search

                  │
                  ▼
          Knowledge System
                  │
                  ▼
            Obsidian Vault

                  │
                  ▼
          Workflow Engine
                  │
                  ▼
                 n8n
```

All services run in isolated Docker containers where applicable.

---

# 30. Design Rules

The following rules are mandatory.

- Every component has one responsibility.
- Agents never access databases directly.
- Agents never communicate directly.
- Managers abstract infrastructure.
- Obsidian is the only source of truth for documentation.
- Qdrant stores only vector embeddings.
- AI plans, infrastructure executes.
- Every external action must be validated.
- Configuration must be externalized.
- Every module must be testable.
- Logging is required for all critical operations.
- Secrets must never be hardcoded.
- Components should be loosely coupled.
- New agents must integrate through the Agent Orchestrator.
- New tools must integrate through the Tool Manager.
- New workflows must integrate through the Workflow Manager.

---

# 31. Technology Stack Mapping

| Layer | Technology |
|--------|------------|
| Desktop | Tauri |
| Frontend | React |
| Backend | FastAPI |
| AI | Gemini / OpenAI / Anthropic / Ollama |
| Agent Framework | LangGraph |
| Knowledge | Obsidian |
| Vector Database | Qdrant |
| Database | PostgreSQL |
| Cache | Redis |
| Automation | n8n |
| Browser Automation | Playwright |
| Speech-to-Text | faster-whisper |
| Text-to-Speech | Gemini Live, Charon voice (replaced Edge-TTS in Phase 10) |
| Containerization | Docker |
| Protocol | MCP |
| Version Control | Git + GitHub |

---

# 32. Future Extensions

The architecture is designed to support future additions without major refactoring.

Potential extensions include:

- Multi-user support
- Distributed agent execution
- Cloud synchronization
- Plugin ecosystem
- Custom workflow marketplace
- Local fine-tuned models
- Advanced scheduling
- Mobile companion application
- Team collaboration features

Each extension should integrate through existing managers and follow the established architectural boundaries.

---

# 33. Summary

The J.A.R.V.I.S architecture is built on a modular, layered, and event-driven design that separates intelligence, knowledge, memory, automation, and infrastructure into independent subsystems.

By enforcing clear communication paths through managers and orchestrators, the system remains scalable, maintainable, secure, and adaptable to future technologies.

Core architectural principles include:

- Modular design
- Event-driven communication
- AI-first planning
- Separation of concerns
- Provider independence
- Knowledge-first architecture
- Workflow-based automation
- Infrastructure abstraction
- Security by design

This architecture serves as the foundation for all future development and architectural decisions within the J.A.R.V.I.S AI Operating System.