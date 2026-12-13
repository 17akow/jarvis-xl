# 🧩 CONTEXT_ENGINE.md

> **Status:** Production
> **Purpose:** Defines how the Context Engine retrieves, ranks, compresses, and assembles context for every LLM request.

---

# 1. Overview

The Context Engine is responsible for constructing the optimal context before every LLM invocation.

Rather than sending the entire conversation or knowledge base, the Context Engine selects only the most relevant information.

Objectives

- Minimize token usage
- Maximize response quality
- Preserve relevant context
- Eliminate duplicate information
- Optimize retrieval performance

---

# 2. Architecture

```
User Request

↓

Conversation Manager

↓

Context Engine

↓

Memory Manager

↓

Knowledge Manager

↓

Planner Context

↓

Prompt Builder

↓

LLM
```

The Context Engine never communicates directly with databases.

---

# 3. Responsibilities

The Context Engine is responsible for

- Gathering context
- Ranking relevance
- Compressing information
- Removing duplicates
- Building prompts
- Managing token limits

---

# 4. Context Sources

Context may come from multiple systems.

Sources

- Current conversation
- Working memory
- Semantic memory
- Reflection memory
- Experience memory
- Knowledge base
- Workflow state
- Tool outputs

---

# 5. Retrieval Pipeline

```
User Query

↓

Intent Detection

↓

Memory Retrieval

↓

Knowledge Retrieval

↓

Ranking

↓

Compression

↓

Prompt Builder

↓

LLM
```

---

# 6. Retrieval Priority

Information is retrieved according to priority.

Priority

1. Current conversation
2. Working memory
3. Planner state
4. Semantic memory
5. Experience memory
6. Reflection memory
7. Knowledge base
8. External search

Higher priority sources override lower priority sources when conflicts occur.

---

# 7. Context Window

The Context Engine respects the maximum context window supported by the selected LLM.

If the available information exceeds the limit, the engine performs intelligent trimming.

Strategies

- Importance-based removal
- Duplicate removal
- Chunk summarization
- Conversation compression

---

# 8. Context Ranking

Each retrieved item receives a relevance score.

Ranking factors

- Semantic similarity
- Importance
- Recency
- Source reliability
- Planner relevance

The highest-ranked items are included first.

---

# 9. Duplicate Removal

Duplicate information should never appear in the final prompt.

Duplicate detection considers

- Semantic similarity
- Metadata
- Source identifiers

Only one canonical representation is retained.

---

# 10. Context Compression

Compression techniques include

- Conversation summarization
- Memory summarization
- Knowledge chunk merging
- Metadata pruning

Compression must preserve essential meaning.

---

# 11. Prompt Builder

The Prompt Builder assembles the final request.

Structure

```
System Prompt

↓

Conversation

↓

Planner Context

↓

Retrieved Memory

↓

Knowledge

↓

Tool Results

↓

User Message
```

The order must remain consistent.

---

# 12. Token Budget

Every context source receives a token allocation.

Example

| Source | Budget |
|---------|---------|
| System Prompt | Fixed |
| Conversation | Dynamic |
| Memory | Dynamic |
| Knowledge | Dynamic |
| Tool Output | Dynamic |
| User Input | Reserved |

Unused budget may be reallocated.

---

# 13. Context Validation

Before sending the prompt to the LLM, the Context Engine validates

- Empty context
- Duplicate entries
- Token limit
- Missing metadata
- Invalid references

Only valid prompts are transmitted.

---

# 14. Security

The Context Engine protects sensitive information.

Rules

- Remove secrets
- Remove API keys
- Remove credentials
- Respect user privacy
- Filter restricted content

Sensitive information must never be included unless explicitly required and authorized.

---

# 15. Summary

The Context Engine is responsible for delivering high-quality, token-efficient prompts by combining conversation history, memory, knowledge, and planner state into a single optimized context.

It serves as the bridge between the AI reasoning layer and the system's long-term knowledge and memory subsystems.

