"""SQLite-backed Conversation Memory + Session store (Phase 3).

Implements the SAME contracts as the in-memory store (``IConversationMemory``
+ ``ISessionStore``), so it is a true drop-in for the chat path — proven by
the chat integration tests passing against both. It authors SQL but executes
it ONLY through the Database Manager (the sole storage-engine owner); it
imports no database driver and holds no connection. Durability, WAL, and
transaction atomicity are the Database Manager's job.

Session model (2A2 debt paid): ``open_session`` mints/resumes a durable
session that outlives any WebSocket connection; the correlation ID stays a
per-request trace elsewhere. One conversation per session for now, created
with the session (kept as its own row so multiple conversations per session
can arrive later without a message-table migration).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from backend.core.interfaces import (
    ConversationTurn,
    IConversationStore,
    LLMRole,
)
from backend.managers.database import DatabaseManager
from backend.memory.conversation import MAX_TURNS_PER_SESSION


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SqliteConversationMemory(IConversationStore):
    """Durable conversation history and durable session identity."""

    def __init__(self, database: DatabaseManager) -> None:
        self._db = database

    async def open_session(self, client_session_id: str | None) -> str:
        if client_session_id is not None:
            existing = await self._db.fetch_one(
                "SELECT id FROM sessions WHERE id = ?", (client_session_id,)
            )
            if existing is not None:
                await self._db.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (_now(), client_session_id),
                )
                return client_session_id
        return await self._create_session()

    async def append_turn(self, session_id: str, role: LLMRole, content: str) -> None:
        conversation_id = await self._ensure_conversation(session_id)
        now = _now()
        async with self._db.transaction() as tx:
            await tx.execute(
                "INSERT INTO messages "
                "(id, conversation_id, role, content, token_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), conversation_id, role, content, None, now),
            )
            await tx.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
            )
            await tx.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))

    async def get_history(self, session_id: str) -> list[ConversationTurn]:
        conversation_id = await self._conversation_id_for(session_id)
        if conversation_id is None:
            return []
        # The most recent window, oldest-first. Order by rowid (monotonic
        # insertion order) rather than the created_at string, so turns
        # written within the same timestamp still order deterministically.
        rows = await self._db.fetch_all(
            "SELECT role, content FROM messages WHERE conversation_id = ? "
            "ORDER BY rowid DESC LIMIT ?",
            (conversation_id, MAX_TURNS_PER_SESSION),
        )
        return [
            ConversationTurn(role=_role(row["role"]), content=str(row["content"]))
            for row in reversed(rows)
        ]

    async def clear(self, session_id: str) -> None:
        conversation_id = await self._conversation_id_for(session_id)
        if conversation_id is None:
            return
        async with self._db.transaction() as tx:
            await tx.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    async def _create_session(self) -> str:
        session_id = str(uuid.uuid4())
        now = _now()
        async with self._db.transaction() as tx:
            await tx.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (session_id, None, now, now),
            )
            await tx.execute(
                "INSERT INTO conversations (id, session_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), session_id, None, now, now),
            )
        return session_id

    async def _ensure_conversation(self, session_id: str) -> str:
        """Return the session's conversation id, creating the session +
        conversation if this ``session_id`` was never opened (keeps
        ``append_turn`` safe to call standalone — e.g. a direct test).
        """
        conversation_id = await self._conversation_id_for(session_id)
        if conversation_id is not None:
            return conversation_id
        now = _now()
        new_conversation_id = str(uuid.uuid4())
        async with self._db.transaction() as tx:
            await tx.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (session_id, None, now, now),
            )
            await tx.execute(
                "INSERT INTO conversations (id, session_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_conversation_id, session_id, None, now, now),
            )
        return new_conversation_id

    async def _conversation_id_for(self, session_id: str) -> str | None:
        row = await self._db.fetch_one(
            "SELECT id FROM conversations WHERE session_id = ? ORDER BY rowid LIMIT 1",
            (session_id,),
        )
        return str(row["id"]) if row is not None else None


def _role(value: object) -> LLMRole:
    """Narrow a stored role string back to the LLMRole literal."""
    role = str(value)
    if role in ("system", "user", "assistant"):
        return role  # type: ignore[return-value]
    # Stored data should never contain another value; be defensive rather
    # than crash the chat path on a surprising row.
    return "user"
