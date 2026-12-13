"""In-memory Conversation Memory (Phase 2A, made async in Phase 3).

Kept as a hermetic, no-I/O implementation of the SAME contracts the SQLite
store implements (``IConversationMemory`` + ``ISessionStore``). Tests that
don't need durability use this; the chat integration tests running green
against BOTH this and the SQLite store is the proof that the persistence
swap is a true drop-in (the chat path's behavior is unchanged).

No persistence: a session's history lives only as long as this object. The
methods are ``async`` only to match the interface (persistence is async);
they do no real awaiting.
"""

from __future__ import annotations

import uuid
from collections import defaultdict, deque

from backend.core.interfaces import (
    ConversationTurn,
    IConversationStore,
    LLMRole,
)

# One obvious place for the prompt-window cap (Phase 2A). Turn-count rather
# than token-precise: ILLMProvider still has no tokenize() (see its docstring),
# so capping turns is an honest, provider-agnostic proxy. Phase 3 note: this
# caps what is fed to the LLM, not what is retained — the SQLite store keeps
# the full record.
MAX_TURNS_PER_SESSION = 20


class InMemoryConversationMemory(IConversationStore):
    """Per-session ring buffer of turns, plus a set of known session ids."""

    def __init__(self) -> None:
        self._sessions: defaultdict[str, deque[ConversationTurn]] = defaultdict(
            lambda: deque(maxlen=MAX_TURNS_PER_SESSION)
        )
        self._known: set[str] = set()

    async def open_session(self, client_session_id: str | None) -> str:
        if client_session_id is not None and client_session_id in self._known:
            return client_session_id
        session_id = str(uuid.uuid4())
        self._known.add(session_id)
        return session_id

    async def append_turn(self, session_id: str, role: LLMRole, content: str) -> None:
        self._known.add(session_id)
        self._sessions[session_id].append(ConversationTurn(role=role, content=content))

    async def get_history(self, session_id: str) -> list[ConversationTurn]:
        # `.get()`, not indexing — reading an unknown session must not create
        # an empty entry via the defaultdict factory.
        return list(self._sessions.get(session_id, ()))

    async def clear(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        self._known.discard(session_id)
