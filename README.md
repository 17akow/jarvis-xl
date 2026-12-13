# J.A.R.V.I.S AI Operating System

> **Implementation status:** running. An always-on voice assistant with a
> desktop HUD, a governed tool layer, durable memory and a knowledge index.
> See the table below for what exists and, just as importantly, what does
> not. For the full target architecture, see the specification documents
> referenced below.

---

## What this is

A modular, event-driven, multi-agent desktop AI Operating System. This
project follows a **documentation-first** process: the complete architecture
was specified before implementation began, and is being built incrementally,
one milestone at a time, against that specification.

## Specification (source of truth)

The authoritative architecture is defined in the project's documentation set
(`ARCHITECTURE.md`, `SYSTEM_DESIGN.md`, `AGENTS.md`, `TOOLS.md`, and 38 other
documents). That documentation is **not duplicated into this repository**
yet — see `docs/DOCS_SOURCE.md` for why, and when that will change.

Implementation must never contradict the specification. Where the
specification itself contains an inconsistency (e.g. duplicate versions of a
document), the resolution taken is recorded in the relevant milestone report,
not silently decided in code.

## Current implementation status

There **is** a runnable application: an always-on voice assistant you talk
to without touching anything, plus a desktop HUD. 774 tests.

| Phase | What landed | Status |
|---|---|---|
| 1 | Service Registry, config, logging, FastAPI skeleton | ✅ |
| 2A–2B | Gemini + Anthropic providers, budget guard, Tool Manager, Policy Engine, HMAC audit log | ✅ |
| 2D–2E | Claude Code tool behind a PreToolUse hook; Agent layer (NL → governed tool calls) | ✅ |
| 3 / 3B | Durable SQLite memory with provenance; Qdrant + local embeddings for semantic recall | ✅ |
| 4 | Workflow Manager, scheduling, notifications | ✅ |
| 5 | Knowledge pipeline (ingest, chunk, embed, recall) | ✅ |
| 6–6.2 | Voice: faster-whisper STT, multi-language (EN/RU/UZ) | ✅ |
| 7–7.1 | The HUD; backend-owned TTS playback with real per-band levels | ✅ |
| 8 | Real-time Gemini Live sessions | ❌ Removed in 12 |
| 9 / 11 | Wake word, then the always-on loop that replaced push-to-talk | ✅ |
| 10 | Charon as the single speaking voice | ✅ |
| 12 | Two-stage wake word, particle core, conversation window, barge-in, web search, screen vision | ✅ |

Known gaps, so the table is not read as more than it is. There is still **no
camera** — `see_screen` reads the display, nothing looks outward. `see_screen`
is L3 and needs per-request approval, which the voice path always denies, so
it is **typed-only** until voice-initiated approvals can reach a connected
HUD. Uzbek dictation is usable but rough; see
`backend/managers/voice_manager.py` for the measurements. Nothing here is
"production ready"; it is one person's machine, running.

`docs/ROADMAP.md` numbers its phases differently from the build order
above — it is the aspirational plan, this table is what exists.

## Directory layout

Structure follows the documented `DIRECTORY_STRUCTURE.md` layout exactly.
See that document for the authoritative description of each directory's
responsibility; brief pointers:

- `backend/` — Python/FastAPI application (agents, managers, services, tools,
  providers, storage, core interfaces, API layer)
- `frontend/` — Tauri + React desktop client (the HUD)
- `config/` — externalized configuration modules
- `knowledge/` — Obsidian vault (knowledge source of truth)
- `workflows/` — n8n workflow definitions/templates
- `tests/` — unit / integration / e2e / performance / security suites
- `scripts/` — setup, migration, deployment, maintenance utilities
- `docker/` — container definitions (added in Milestone 7)

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

A `GEMINI_API_KEY` is the one thing genuinely required — it powers the
model, the Charon speaking voice, and the Uzbek ear. `ANTHROPIC_API_KEY` is
optional and approval-gated; without it Claude simply reports unhealthy.
Keys live in the OS keychain, not in the repo.

## Running it

Two processes. The backend opens the microphone on startup, so macOS will
ask for permission the first time:

```bash
.venv/bin/python -m backend.main
```

```bash
npm --prefix frontend run dev
```

Then say **"hey jarvis"**. A bare "jarvis" also works — it is confirmed by a
local transcription check rather than the wake model alone, because that
model only hears the bare name reliably for some voices (the sweep is in
`backend/managers/wake_word.py`). Once it answers you can keep talking
without repeating the wake word, and say "hey jarvis" over the top of a
reply to cut it short.

## Contributing

See `CONTRIBUTING.md` and `CODING_STANDARDS.md` in the specification set.
All work proceeds one milestone at a time; each milestone leaves the project
in a working, testable state.

## License

Released under the [MIT License](LICENSE).
