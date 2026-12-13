"""The speaking engine's pre-opened connection (Phase 12).

Hermetic — a stub standing in for the SDK, so this asserts the DECISIONS
(when a spare is used, when it is discarded, what happens when it dies)
without opening a socket or spending quota.

Measured on the real API, for the record: 1.79-1.84s to first audio cold
against 1.26-1.54s on a connection already open. Roughly half a second off
the wait before Charon starts talking, every time.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.core.interfaces import SynthesisError
from backend.providers.gemini_tts import GeminiCharonTTS


class _Connection:
    def __init__(self, owner: _Client, fail: bool = False) -> None:
        self._owner = owner
        self._fail = fail
        self.closed = False

    async def __aenter__(self) -> object:
        if self._fail:
            raise RuntimeError("handshake refused")
        self._owner.opened += 1
        return object()

    async def __aexit__(self, *_: object) -> None:
        self.closed = True


class _Live:
    def __init__(self, owner: _Client) -> None:
        self._owner = owner

    def connect(self, **_: object) -> _Connection:
        conn = _Connection(self._owner, fail=self._owner.fail_next)
        self._owner.fail_next = False
        self._owner.connections.append(conn)
        return conn


class _Aio:
    def __init__(self, owner: _Client) -> None:
        self.live = _Live(owner)


class _Client:
    def __init__(self) -> None:
        self.opened = 0
        self.fail_next = False
        self.connections: list[_Connection] = []
        self.aio = _Aio(self)


def _engine() -> tuple[GeminiCharonTTS, _Client]:
    tts = GeminiCharonTTS()
    client = _Client()
    tts._client = client  # type: ignore[assignment]  # noqa: SLF001
    return tts, client


async def _settle() -> None:
    """Let the background prewarm task run."""
    for _ in range(5):
        await asyncio.sleep(0)


class TestTheSpare:
    async def test_a_matching_spare_is_reused(self) -> None:
        tts, client = _engine()
        tts._schedule_prewarm("en")  # noqa: SLF001
        await _settle()
        opened_before = client.opened

        _conn, _session = await tts._take_session("en")  # noqa: SLF001
        assert client.opened == opened_before, "should have used the spare, not opened another"

    async def test_a_different_language_discards_the_spare(self) -> None:
        """The language is baked into the session's system instruction, so a
        spare opened for English genuinely cannot speak Uzbek. Speaking the
        wrong language quickly is worse than speaking the right one late."""
        tts, client = _engine()
        tts._schedule_prewarm("en")  # noqa: SLF001
        await _settle()
        spare_conn = client.connections[-1]

        await tts._take_session("uz")  # noqa: SLF001
        assert spare_conn.closed, "the mismatched spare should have been closed"

    async def test_no_spare_simply_connects(self) -> None:
        tts, client = _engine()
        await tts._take_session("en")  # noqa: SLF001
        assert client.opened == 1

    async def test_a_spare_is_taken_only_once(self) -> None:
        tts, client = _engine()
        tts._schedule_prewarm("en")  # noqa: SLF001
        await _settle()

        await tts._take_session("en")  # noqa: SLF001  (uses the spare)
        opened = client.opened
        await tts._take_session("en")  # noqa: SLF001  (must connect fresh)
        assert client.opened == opened + 1


class TestFailureIsNotFatal:
    async def test_a_prewarm_that_fails_leaves_no_spare(self) -> None:
        """Best-effort by design: the next utterance just connects cold."""
        tts, client = _engine()
        client.fail_next = True
        tts._schedule_prewarm("en")  # noqa: SLF001
        await _settle()
        assert tts._spare is None  # noqa: SLF001

    async def test_a_failed_cold_connect_is_a_synthesis_error(self) -> None:
        tts, client = _engine()
        client.fail_next = True
        with pytest.raises(SynthesisError):
            await tts._take_session("en")  # noqa: SLF001


class TestShutdown:
    async def test_aclose_releases_the_spare(self) -> None:
        """An idle socket must not outlive the process warming it."""
        tts, client = _engine()
        tts._schedule_prewarm("en")  # noqa: SLF001
        await _settle()
        spare_conn = client.connections[-1]

        await tts.aclose()
        assert spare_conn.closed
        assert tts._spare is None  # noqa: SLF001

    async def test_aclose_is_safe_with_nothing_warmed(self) -> None:
        tts, _ = _engine()
        await tts.aclose()  # must not raise
