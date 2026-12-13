# 📘 PROJECT_RULES.md

> **Status:** Production
> **Purpose:** Defines the mandatory development, architecture, coding, and operational rules for the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

This document contains the non-negotiable rules that every contributor, AI agent, and future developer must follow.

These rules exist to keep the project maintainable, scalable, secure, and consistent.

Breaking these rules requires an explicit architectural decision.

---

# 2. General Principles

The project follows these core principles.

- Simplicity
- Modularity
- Readability
- Maintainability
- Scalability
- Security
- Testability
- Extensibility

---

# 3. Architecture Rules

### Rule 1

Never bypass the architecture.

Correct

```
Planner

↓

Agent

↓

Manager

↓

Infrastructure
```

Incorrect

```
Planner

↓

Database
```

---

### Rule 2

Agents never communicate directly.

Communication always goes through the Agent Orchestrator.

---

### Rule 3

Managers are the only layer allowed to access infrastructure.

---

### Rule 4

Business logic must never exist inside tools.

---

### Rule 5

Infrastructure never contains AI logic.

---

# 4. Coding Rules

Every source file must follow these rules.

- Small focused modules
- Clear naming
- Type hints
- Docstrings
- Consistent formatting
- Explicit error handling

Avoid

- God classes
- Global state
- Circular dependencies
- Duplicate code

---

# 5. Directory Rules

Every directory has one responsibility.

Example

```
backend/

agents/

managers/

models/

tools/

workflows/

memory/

knowledge/

database/

api/

config/

utils/
```

Never mix unrelated modules.

---

# 6. Naming Conventions

Classes

```
ConversationManager
```

Agents

```
CodingAgent
```

Managers

```
MemoryManager
```

Interfaces

```
BaseTool
```

Files

```
memory_manager.py
```

Constants

```
MAX_CONTEXT_SIZE
```

---

# 7. Agent Rules

Every agent must:

- Have one responsibility
- Be stateless
- Return structured output
- Never access infrastructure directly
- Never communicate directly with another agent
- Use Managers for external interactions

---

# 8. Manager Rules

Managers are responsible for:

- Validation
- Permissions
- Resource management
- Infrastructure communication
- Error handling

Managers must not contain AI reasoning.

---

# 9. Tool Rules

Tools only execute actions.

They must never:

- Plan
- Reason
- Make business decisions
- Store application state

Every tool must be deterministic whenever possible.

---

# 10. Knowledge Rules

Knowledge is managed through the Knowledge System.

Rules

- Obsidian is the canonical source.
- Qdrant stores only embeddings.
- Documentation is written in Markdown.
- Metadata must accompany every document.
- AI never edits vector data directly.

---

# 11. Memory Rules

Only meaningful information becomes long-term memory.

Working memory must remain temporary.

Semantic memory must be searchable.

Reflection memory should improve future reasoning.

---

# 12. Workflow Rules

Automation follows this chain.

```
Planner

↓

Workflow Manager

↓

Workflow Engine

↓

Execution Adapter

↓

n8n
```

Agents must never communicate directly with n8n.

---

# 13. Database Rules

PostgreSQL

Stores

- Users
- Sessions
- Settings
- Logs
- Tasks

Redis

Stores

- Cache
- Queues
- Temporary state

Qdrant

Stores

- Embeddings only

Databases must never be accessed directly by agents.

---

# 14. Configuration Rules

Configuration belongs outside source code.

Allowed sources

- Environment Variables
- .env
- Configuration files

Never hardcode

- API Keys
- Passwords
- Tokens
- Secrets

---

# 15. Security Rules

Mandatory security requirements.

- Validate all inputs.
- Sanitize external data.
- Use least-privilege permissions.
- Encrypt sensitive information.
- Never expose secrets.
- Log privileged operations.
- Require confirmation for destructive actions.

---

# 16. Logging Rules

Every critical operation must be logged.

Include

- Timestamp
- Component
- Execution time
- Status
- Error type

Never log

- Passwords
- API Keys
- Tokens
- Personal secrets

---

# 17. Error Handling Rules

Errors must never be ignored.

Every error should

- Be classified
- Be logged
- Return a meaningful message
- Trigger retries when appropriate

Never swallow exceptions silently.

---

# 18. Testing Rules

Every new component must include tests.

Minimum requirements

- Unit tests
- Integration tests (when applicable)

Critical components should also include end-to-end testing.

---

# 19. Git Rules

Every commit should represent one logical change.

Commit messages should be descriptive.

Example

```
feat(memory): implement semantic memory ranking
```

Avoid generic messages like

```
update
fix
changes
```

---

# 20. Documentation Rules

Every public component must be documented.

Documentation should include

- Purpose
- Responsibilities
- Inputs
- Outputs
- Dependencies

Documentation is treated as part of the source code.

---

# 21. Dependency Rules

Dependencies should be minimal.

Before adding a dependency ask:

- Is it maintained?
- Is it secure?
- Is it necessary?
- Can existing code solve the problem?

Unused dependencies should be removed.

---

# 22. Performance Rules

Optimize only after measuring.

Prefer

- Lazy loading
- Caching
- Connection pooling
- Streaming
- Parallel execution where safe

Avoid premature optimization.

---

# 23. Code Review Rules

Before merging, verify:

- Architecture compliance
- Coding standards
- Security
- Performance impact
- Documentation
- Tests

Every change should improve the project.

---

# 24. Future Development Rules

Future features must:

- Respect existing architecture
- Use Managers
- Integrate with the Agent Orchestrator
- Register through the Tool Manager when applicable
- Remain backward compatible whenever possible

Large architectural changes should be documented before implementation.

---

# 25. Summary

These rules define the engineering standards for the J.A.R.V.I.S AI Operating System.

Every contributor is expected to follow them consistently.

The long-term quality of the project depends on enforcing these principles throughout development.
