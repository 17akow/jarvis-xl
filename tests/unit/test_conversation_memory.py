"""Unit tests for backend.memory.conversation.InMemoryConversationMemory —
the append/get/clear contract, drop-oldest-first eviction at the cap, and
(Phase 3) durable-session identity. The methods are ``async`` now (the
interface went async so persistence can go through the async Database
Manager); the in-memory store does no real I/O.
"""

from __future__ import annotations

from backend.memory.conversation import MAX_TURNS_PER_SESSION, InMemoryConversationMemory


class TestAppendAndGetHistory:
    async def test_unknown_session_returns_empty_history(self) -> None:
        memory = InMemoryConversationMemory()

        assert await memory.get_history("no-such-session") == []

    async def test_appended_turns_are_returned_oldest_first(self) -> None:
        memory = InMemoryConversationMemory()
        await memory.append_turn("s1", "user", "hi")
        await memory.append_turn("s1", "assistant", "hello")

        history = await memory.get_history("s1")

        assert [(t.role, t.content) for t in history] == [
            ("user", "hi"),
            ("assistant", "hello"),
        ]

    async def test_sessions_are_isolated(self) -> None:
        memory = InMemoryConversationMemory()
        await memory.append_turn("s1", "user", "session one message")
        await memory.append_turn("s2", "user", "session two message")

        assert [t.content for t in await memory.get_history("s1")] == ["session one message"]
        assert [t.content for t in await memory.get_history("s2")] == ["session two message"]

    async def test_reading_an_unknown_session_does_not_create_it(self) -> None:
        """Guards against a defaultdict-factory footgun: a mere read
        must not fabricate an empty session entry.
        """
        memory = InMemoryConversationMemory()

        await memory.get_history("never-appended-to")

        assert "never-appended-to" not in memory._sessions  # noqa: SLF001


class TestEvictionAtCap:
    async def test_history_stays_at_the_cap_once_exceeded(self) -> None:
        memory = InMemoryConversationMemory()
        for i in range(MAX_TURNS_PER_SESSION + 5):
            await memory.append_turn("s1", "user", f"turn {i}")

        assert len(await memory.get_history("s1")) == MAX_TURNS_PER_SESSION

    async def test_oldest_turns_are_dropped_first(self) -> None:
        memory = InMemoryConversationMemory()
        for i in range(MAX_TURNS_PER_SESSION + 3):
            await memory.append_turn("s1", "user", f"turn {i}")

        history = await memory.get_history("s1")

        contents = [t.content for t in history]
        assert contents[0] == "turn 3"
        assert contents[-1] == f"turn {MAX_TURNS_PER_SESSION + 2}"
        assert "turn 0" not in contents


class TestClear:
    async def test_clear_discards_the_session(self) -> None:
        memory = InMemoryConversationMemory()
        await memory.append_turn("s1", "user", "hi")

        await memory.clear("s1")

        assert await memory.get_history("s1") == []

    async def test_clear_of_unknown_session_does_not_raise(self) -> None:
        memory = InMemoryConversationMemory()

        await memory.clear("never-existed")  # must not raise


class TestSessionIdentity:
    """Phase 3: a session is durable and backend-minted; a client-supplied id
    is resumed only if known, never trusted to create a session.
    """

    async def test_open_without_id_mints_a_new_session(self) -> None:
        memory = InMemoryConversationMemory()

        session_id = await memory.open_session(None)

        assert session_id
        # Re-opening with that id resumes it (same id back).
        assert await memory.open_session(session_id) == session_id

    async def test_unknown_client_id_is_not_trusted_and_mints_new(self) -> None:
        memory = InMemoryConversationMemory()

        minted = await memory.open_session("attacker-chosen-id")

        assert minted != "attacker-chosen-id"

    async def test_appended_session_is_resumable(self) -> None:
        memory = InMemoryConversationMemory()
        await memory.append_turn("s-durable", "user", "hi")

        # A session that has history is known and resumes under its own id.
        assert await memory.open_session("s-durable") == "s-durable"
