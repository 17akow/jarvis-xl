# 🧠 PROMPTING_GUIDE.md

> **Status:** Production
> **Purpose:** Defines the prompt engineering standards, prompt architecture, and prompt lifecycle used throughout the J.A.R.V.I.S AI Operating System.

---

# 1. Overview

Prompting is a core capability of J.A.R.V.I.S.

Every interaction with a Large Language Model (LLM) is constructed through a standardized prompting pipeline.

Objectives

- Consistency
- Predictability
- High-quality reasoning
- Efficient token usage
- Secure prompt construction
- Provider independence

---

# 2. Prompt Architecture

```
System Prompt

↓

Developer Instructions

↓

Planner Context

↓

Conversation Context

↓

Memory

↓

Knowledge

↓

Tool Results

↓

User Request
```

Prompt order must remain consistent across providers.

---

# 3. Responsibilities

The Prompting System is responsible for

- Prompt construction
- Context assembly
- Instruction ordering
- Prompt validation
- Token optimization
- Response formatting

---

# 4. Design Principles

Prompt engineering follows

- Clear instructions
- Minimal ambiguity
- Structured context
- Deterministic ordering
- Token efficiency
- Separation of concerns

---

# 5. Prompt Layers

Every prompt contains multiple layers.

### System Layer

Defines global AI behavior.

### Developer Layer

Defines application rules.

### Planner Layer

Defines execution objectives.

### Context Layer

Provides retrieved memory and knowledge.

### User Layer

Contains the user's request.

Each layer has a specific responsibility.

---

# 6. System Prompt

The System Prompt defines immutable behavior.

Examples

- Personality
- Safety rules
- Architecture rules
- Communication style
- System capabilities

The System Prompt should remain stable.

---

# 7. Developer Prompt

Developer instructions define application-specific behavior.

Examples

- Architecture constraints
- Tool usage rules
- Workflow rules
- Memory rules
- Coding conventions

Developer prompts are maintained by the application.

---

# 8. Planner Prompt

The Planner receives structured planning instructions.

Responsibilities

- Understand intent
- Build execution plans
- Decide agent usage
- Avoid direct execution

The Planner never executes tools directly.

---

# 9. Context Prompt

The Context Layer includes

- Conversation history
- Working memory
- Semantic memory
- Knowledge retrieval
- Active workflow state
- Tool outputs

Only relevant information should be included.

---

# 10. User Prompt

The user request is appended last.

It must remain unchanged except for necessary normalization such as whitespace cleanup or encoding corrections.

The user's intent should never be altered.

---

# 11. Prompt Construction Pipeline

```
User Request

↓

Context Engine

↓

Prompt Builder

↓

Validation

↓

Token Optimization

↓

LLM
```

The Prompt Builder is responsible for assembling the final prompt.

---

# 12. Prompt Templates

Prompt templates provide reusable structures.

Examples

- Coding
- Research
- Planning
- Debugging
- Documentation
- Vision
- Automation

Templates improve consistency.

---

# 13. Token Optimization

Optimization techniques include

- Duplicate removal
- Context compression
- Memory ranking
- Knowledge ranking
- Summarization

Token optimization must preserve meaning.

---

# 14. Prompt Validation

Before sending a prompt

Verify

- Required context
- Token budget
- Duplicate content
- Invalid references
- Missing instructions

Only valid prompts are transmitted.

---

# 15. Structured Outputs

Where supported, prompts should request structured responses.

Examples

- JSON
- Markdown
- Tables
- Bullet lists
- XML

Structured outputs simplify downstream processing.

---

# 16. Tool Usage Instructions

Prompt rules define when tools may be used.

Examples

- Use Browser Tool only when external information is required.
- Use Memory Tool for long-term retrieval.
- Use Workflow Engine for automation.
- Never bypass the Tool Manager.

Tool usage policies remain centralized.

---

# 17. Security

Prompts must never include

- API keys
- Passwords
- Private credentials
- Internal secrets

Sensitive information is removed during prompt construction.

---

# 18. Hallucination Reduction

Prompting strategies include

- Retrieved context
- Explicit uncertainty handling
- Knowledge grounding
- Source prioritization
- Structured planning

The model should avoid unsupported assumptions.

---

# 19. Provider Independence

Prompt construction remains independent of any specific LLM provider.

Provider-specific formatting is handled by the Model Provider layer.

Business logic should never depend on provider syntax.

---

# 20. Versioning

Prompt templates are versioned.

Version metadata includes

- Template ID
- Version
- Last Updated
- Author
- Change Notes

Breaking changes require a new version.

---

# 21. Testing

Prompt templates should be validated using

- Regression tests
- Golden output tests
- Token usage analysis
- Performance benchmarks

Changes should be measurable before deployment.

---

# 22. Monitoring

Metrics include

- Prompt size
- Token usage
- Response latency
- Success rate
- Tool invocation rate

Monitoring supports continuous optimization.

---

# 23. Future Enhancements

Planned capabilities

- Adaptive prompt optimization
- Automatic prompt evaluation
- Multi-agent prompt coordination
- Prompt A/B testing
- Dynamic template selection
- AI-assisted prompt refinement

The architecture should support these capabilities without redesign.

---

# 24. Design Rules

Mandatory rules

- Prompt layers follow a fixed order.
- User input is preserved.
- Retrieved context must be relevant.
- Sensitive data must be removed.
- Prompt templates are versioned.
- Structured outputs are preferred.
- Prompt construction is provider-independent.

---

# 25. Summary

The Prompting System provides a standardized, secure, and extensible framework for constructing high-quality prompts across the J.A.R.V.I.S AI Operating System.

By combining structured prompt layers, intelligent context retrieval, token optimization, and provider-independent templates, the system delivers consistent and reliable interactions with multiple AI models while remaining maintainable and scalable.
