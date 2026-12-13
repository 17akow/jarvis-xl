# 🏗️ TECH_STACK.md

> **Status:** Production
> **Purpose:** Defines the official technology stack used by the J.A.R.V.I.S AI Operating System and explains the responsibility of each technology.

---

# 1. Overview

The technology stack is selected based on

- Scalability
- Reliability
- Developer Experience
- Performance
- Maintainability
- Extensibility

Every technology has a clearly defined responsibility.

---

# 2. High-Level Stack

```
Desktop
│
├── Tauri
├── React
├── TypeScript
│
Backend
│
├── Python
├── FastAPI
├── LangGraph
│
Infrastructure
│
├── PostgreSQL
├── Redis
├── Qdrant
├── Docker
│
Knowledge
│
├── Obsidian
│
Automation
│
├── n8n
│
AI
│
├── Gemini
├── OpenAI
├── Anthropic
├── Ollama
│
Browser
│
└── Playwright
```

---

# 3. Desktop

## Tauri

Purpose

- Native desktop application
- Secure Rust backend
- Lightweight distribution
- System integration

Responsibilities

- Window management
- Native APIs
- Desktop packaging

---

## React

Purpose

- User Interface
- Component Architecture
- Reactive Updates

Responsibilities

- Dashboard
- Chat
- Settings
- Notifications
- Workflow Visualization

---

## TypeScript

Purpose

- Static typing
- Better tooling
- Maintainable frontend

Used throughout the frontend.

---

# 4. Backend

## Python

Purpose

- AI orchestration
- Business logic
- Agent implementation
- Tool integration

---

## FastAPI

Purpose

- REST API
- WebSocket API
- Dependency Injection
- OpenAPI

Responsibilities

- Backend services
- Authentication
- API routing

---

## LangGraph

Purpose

- Multi-agent orchestration
- State management
- Agent execution graph

Responsibilities

- Planner execution
- Agent coordination
- Long-running workflows

---

# 5. AI Providers

Supported providers

- Gemini
- OpenAI
- Anthropic
- Ollama

Provider selection occurs through the AI Manager.

The application remains provider-independent.

---

# 6. Memory

## PostgreSQL

Stores

- Conversations
- Users
- Settings
- Workflow history
- Metadata

---

## Redis

Stores

- Cache
- Sessions
- Queues
- Temporary state

---

## Qdrant

Stores

- Vector embeddings
- Semantic memory
- Knowledge embeddings

---

# 7. Knowledge

## Obsidian

Acts as the source of truth.

Stores

- Markdown notes
- Documentation
- Knowledge articles

Qdrant stores only vector representations.

---

# 8. Automation

## n8n

Purpose

- Workflow execution
- Third-party integrations
- Scheduled automation

AI communicates only through

Workflow Manager

↓

Workflow Engine

↓

Execution Adapter

↓

n8n

---

# 9. Browser Automation

## Playwright

Responsibilities

- Browser control
- Navigation
- Data extraction
- Form interaction
- Screenshot capture

All browser automation uses Playwright.

---

# 10. Speech

Speech-to-Text

- faster-whisper

Text-to-Speech

- EdgeTTS

Voice services remain provider-independent.

---

# 11. Containerization

## Docker

Purpose

- Reproducible environments
- Service isolation
- Deployment

Containers include

- Backend
- PostgreSQL
- Redis
- Qdrant
- n8n

---

# 12. Development Tools

Examples

- Git
- GitHub
- VS Code
- Ruff
- Black
- Pytest
- MyPy

Development tools remain replaceable.

---

# 13. Monitoring

Supported integrations

- Prometheus
- Grafana
- Loki
- OpenTelemetry

Monitoring remains optional but recommended.

---

# 14. Security

Security technologies

- TLS
- JWT
- Environment Variables
- Secret Management
- Audit Logging

Security is enforced independently of the chosen technology stack.

---

# 15. Design Principles

Technology selection follows

- Best tool for the job
- Minimal coupling
- Clear responsibilities
- Replaceable components
- Production readiness

Every technology should solve one primary problem.

---

# 16. Replacement Policy

Any technology may be replaced if

- Better performance exists
- Better maintenance exists
- Licensing changes
- Project requirements evolve

Only abstraction layers communicate with technologies.

Business logic must remain unchanged.

---

# 17. Compatibility

The stack supports

- macOS
- Linux
- Windows

Platform-specific behavior remains isolated.

---

# 18. Future Technologies

Potential additions

- Temporal
- Kafka
- Milvus
- S3-compatible storage
- Kubernetes
- Ray
- LiteLLM

The architecture is designed to accommodate future technologies without major redesign.

---

# 19. Design Rules

Mandatory rules

- Technologies communicate through managers.
- Providers remain interchangeable.
- Infrastructure is abstracted.
- Business logic is technology-independent.
- Obsidian is the source of truth.
- Qdrant stores vectors only.
- AI never communicates directly with n8n.

---

# 20. Summary

The Technology Stack defines a modular, production-ready foundation for the J.A.R.V.I.S AI Operating System.

By combining modern desktop technologies, scalable backend services, flexible AI providers, semantic memory, workflow automation, and robust infrastructure, the architecture remains maintainable, extensible, and provider-independent while supporting future growth.