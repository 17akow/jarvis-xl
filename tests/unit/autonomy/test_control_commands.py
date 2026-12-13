"""The command grammar (§6.5, §14).

Parsing is asserted separately from execution, because the two fail
differently: a parser bug misreads a command the owner typed correctly,
while an authorization bug reads a command the owner never typed. The
second is the security one.
"""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.cowork_harness import (
    OWNER_CHAT_ID,
    open_autonomy,
    open_channels,
    open_stack,
    seed_owner_thread,
)

from backend.services.control_commands import parse


class TestParsing:
    def test_a_plain_command(self) -> None:
        parsed = parse("/status")
        assert parsed is not None
        assert parsed.verb == "status"

    def test_an_argument_and_a_remainder(self) -> None:
        parsed = parse("/send ABC123 hello there, how are you")
        assert parsed is not None
        assert (parsed.verb, parsed.argument) == ("send", "ABC123")
        assert parsed.rest == "hello there, how are you"

    def test_a_botname_suffix_is_stripped(self) -> None:
        """Telegram appends @botname in groups. That must not be the
        reason a kill switch does not fire."""
        parsed = parse("/kill@jarvis_xlbot")
        assert parsed is not None
        assert parsed.verb == "kill"

    def test_case_does_not_matter(self) -> None:
        """Phone keyboards capitalize."""
        parsed = parse("/KILL")
        assert parsed is not None
        assert parsed.verb == "kill"

    def test_leading_and_trailing_space_is_tolerated(self) -> None:
        parsed = parse("   /pause  because I am asleep  ")
        assert parsed is not None
        assert parsed.verb == "pause"

    def test_ordinary_text_is_not_a_command(self) -> None:
        assert parse("status please") is None
        assert parse("what is 3/4 of that?") is None
        assert parse("") is None

    def test_a_bare_slash_is_not_a_command(self) -> None:
        assert parse("/") is None


class TestAuthorization:
    """§14: "authorized against the owner's chat ID"."""

    async def _fixture(self, tmp_path: Path):
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        await seed_owner_thread(stack, channel)
        return stack, autonomy

    async def test_the_owner_is_recognised(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            assert autonomy.commands.looks_like_a_command(OWNER_CHAT_ID, "/kill")
        finally:
            await stack.close()

    async def test_a_strangers_command_is_not_a_command_at_all(
        self, tmp_path: Path
    ) -> None:
        """Not "a command that fails authorization" — that would leak
        that the command exists and would run attacker-controlled text
        through the parser. It falls through to the reply path, where the
        guardrails see it."""
        stack, autonomy = await self._fixture(tmp_path)
        try:
            assert not autonomy.commands.looks_like_a_command("chat-999", "/kill")
            assert not autonomy.commands.looks_like_a_command("chat-999", "/pause forever")
        finally:
            await stack.close()

    async def test_ordinary_owner_text_is_not_a_command(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            assert not autonomy.commands.looks_like_a_command(
                OWNER_CHAT_ID, "remind me to call Dilshod"
            )
        finally:
            await stack.close()


class TestExecution:
    async def _fixture(self, tmp_path: Path):
        stack = await open_stack(tmp_path)
        channel = open_channels(stack)
        autonomy = open_autonomy(stack, channel)
        await seed_owner_thread(stack, channel)
        await stack.manager.start()
        return stack, autonomy

    async def test_status_reports_the_zone(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            answer = await autonomy.commands.handle("/status", correlation_id="c")
            assert "running" in answer
            assert "pending drafts: 0" in answer
        finally:
            await stack.close()

    async def test_pause_then_resume(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            assert "Paused" in await autonomy.commands.handle(
                "/pause dinner", correlation_id="c"
            )
            status = await autonomy.commands.handle("/status", correlation_id="c")
            assert "paused" in status and "dinner" in status

            assert "Resumed" in await autonomy.commands.handle("/resume", correlation_id="c")
        finally:
            await stack.close()

    async def test_an_unknown_command_lists_the_known_ones(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            answer = await autonomy.commands.handle("/launch", correlation_id="c")
            assert "Unknown command" in answer
            assert "/kill" in answer
        finally:
            await stack.close()

    async def test_send_without_an_id_asks_which_one(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            answer = await autonomy.commands.handle("/send", correlation_id="c")
            assert "Which one" in answer
        finally:
            await stack.close()

    async def test_an_unknown_draft_id_says_so(self, tmp_path: Path) -> None:
        stack, autonomy = await self._fixture(tmp_path)
        try:
            answer = await autonomy.commands.handle("/send ZZZZZZ", correlation_id="c")
            assert "No draft" in answer
        finally:
            await stack.close()
