"""Fan-out from the process-wide voice loop to connected HUDs (Phase 11).

The loop has no connection of its own and the HUD has no loop of its own,
so everything worth asserting here is about what happens at the seam —
especially the cases that are NORMAL rather than exceptional: nobody
watching, and a watcher that has gone away mid-sentence.
"""

from __future__ import annotations

from pydantic import BaseModel

from backend.services.voice_broadcast import VoiceBroadcast


class _Msg(BaseModel):
    text: str = "hello"


class TestDelivery:
    async def test_every_watcher_receives_the_event(self) -> None:
        seen_a: list[BaseModel] = []
        seen_b: list[BaseModel] = []

        async def a(m: BaseModel) -> None:
            seen_a.append(m)

        async def b(m: BaseModel) -> None:
            seen_b.append(m)

        bus = VoiceBroadcast()
        bus.subscribe(a)
        bus.subscribe(b)
        await bus.publish(_Msg())

        assert len(seen_a) == 1
        assert len(seen_b) == 1

    async def test_publishing_with_nobody_watching_is_normal(self) -> None:
        """Jarvis answers whether or not a window is open, so this is the
        ordinary case — not an error to guard against."""
        await VoiceBroadcast().publish(_Msg())  # must not raise

    async def test_unsubscribing_stops_delivery(self) -> None:
        seen: list[BaseModel] = []

        async def watcher(m: BaseModel) -> None:
            seen.append(m)

        bus = VoiceBroadcast()
        bus.subscribe(watcher)
        bus.unsubscribe(watcher)
        await bus.publish(_Msg())

        assert seen == []


class TestAWatcherThatWentAway:
    async def test_a_failing_watcher_is_dropped_not_retried(self) -> None:
        """A closed socket is how a HUD leaves. Retrying it would hold up
        the spoken reply the owner is waiting to hear."""

        async def dead(m: BaseModel) -> None:
            raise RuntimeError("socket closed")

        bus = VoiceBroadcast()
        bus.subscribe(dead)
        await bus.publish(_Msg())

        assert bus.watcher_count == 0

    async def test_one_dead_watcher_does_not_stop_the_others(self) -> None:
        seen: list[BaseModel] = []

        async def dead(m: BaseModel) -> None:
            raise RuntimeError("socket closed")

        async def alive(m: BaseModel) -> None:
            seen.append(m)

        bus = VoiceBroadcast()
        bus.subscribe(dead)
        bus.subscribe(alive)
        await bus.publish(_Msg())

        assert len(seen) == 1
        assert bus.watcher_count == 1
