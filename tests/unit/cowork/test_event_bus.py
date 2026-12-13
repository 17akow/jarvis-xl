"""The Event Bus contract (EVENT_SYSTEM.md).

The rules under test are the ones §25 lists as mandatory: events are
immutable, handlers are idempotent (enforced by event ID), every event
carries metadata, and one failing subscriber must not affect others.
"""

from __future__ import annotations

import dataclasses

import pytest

from backend.core.interfaces import Event
from backend.events.bus import InProcessEventBus
from backend.events.types import (
    COWORK_PATTERN,
    COWORK_SOURCE,
    COWORK_TASK_PATTERN,
    COWORK_ZONE_PATTERN,
    CoworkEvent,
    make_event,
)


def _event(event_type: CoworkEvent = CoworkEvent.TASK_CREATED, **payload: object) -> Event:
    return make_event(event_type, source=COWORK_SOURCE, payload=payload)


class TestEventEnvelope:
    def test_every_documented_field_is_populated(self) -> None:
        # EVENT_SYSTEM.md §8 plus COWORK_ZONE.md §9's trace_id.
        event = _event(task_id="t1")
        assert event.event_id
        assert event.event_type == "cowork.task.created"
        assert event.timestamp.tzinfo is not None
        assert event.source == COWORK_SOURCE
        assert event.correlation_id
        assert event.trace_id
        assert event.version == "1.0"
        assert event.payload == {"task_id": "t1"}

    def test_events_are_immutable(self) -> None:
        # §8/§25: immutable after publication.
        event = _event()
        with pytest.raises(dataclasses.FrozenInstanceError):
            event.event_type = "tampered"  # type: ignore[misc]

    def test_each_publication_gets_a_distinct_event_id(self) -> None:
        # The id is the idempotency key, so it must be unique per
        # publication rather than per logical occurrence.
        ids = {_event().event_id for _ in range(50)}
        assert len(ids) == 50

    def test_an_explicit_correlation_id_is_preserved(self) -> None:
        event = make_event(
            CoworkEvent.TASK_CLAIMED,
            source=COWORK_SOURCE,
            payload={},
            correlation_id="trace-1",
        )
        assert event.correlation_id == "trace-1"
        assert event.trace_id == "trace-1"

    def test_the_payload_is_copied_not_aliased(self) -> None:
        # A caller mutating its dict afterwards must not retroactively
        # change an event that has already been published.
        payload = {"n": 1}
        event = make_event(CoworkEvent.TASK_CREATED, source=COWORK_SOURCE, payload=payload)
        payload["n"] = 2
        assert event.payload == {"n": 1}


class TestRouting:
    async def test_an_exact_subscription_receives_only_its_type(self) -> None:
        bus = InProcessEventBus()
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_type)

        bus.subscribe(CoworkEvent.TASK_CREATED, handler)
        await bus.publish(_event(CoworkEvent.TASK_CREATED))
        await bus.publish(_event(CoworkEvent.TASK_COMPLETED))
        assert seen == ["cowork.task.created"]

    async def test_a_prefix_subscription_receives_its_whole_category(self) -> None:
        bus = InProcessEventBus()
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_type)

        bus.subscribe(COWORK_TASK_PATTERN, handler)
        await bus.publish(_event(CoworkEvent.TASK_CREATED))
        await bus.publish(_event(CoworkEvent.TASK_FAILED))
        await bus.publish(_event(CoworkEvent.ZONE_STARTED))
        assert seen == ["cowork.task.created", "cowork.task.failed"]

    async def test_the_zone_pattern_excludes_task_events(self) -> None:
        bus = InProcessEventBus()
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_type)

        bus.subscribe(COWORK_ZONE_PATTERN, handler)
        await bus.publish(_event(CoworkEvent.ZONE_PAUSED))
        await bus.publish(_event(CoworkEvent.TASK_CREATED))
        assert seen == ["cowork.zone.paused"]

    async def test_multiple_subscribers_all_receive_one_event(self) -> None:
        # §17: multiple subscribers may receive the same event.
        bus = InProcessEventBus()
        received: list[str] = []

        async def first(event: Event) -> None:
            received.append("first")

        async def second(event: Event) -> None:
            received.append("second")

        bus.subscribe(COWORK_PATTERN, first)
        bus.subscribe(CoworkEvent.TASK_CREATED, second)
        await bus.publish(_event(CoworkEvent.TASK_CREATED))
        assert sorted(received) == ["first", "second"]

    async def test_unsubscribe_stops_delivery(self) -> None:
        bus = InProcessEventBus()
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_type)

        bus.subscribe(COWORK_PATTERN, handler)
        await bus.publish(_event())
        bus.unsubscribe(COWORK_PATTERN, handler)
        await bus.publish(_event())
        assert len(seen) == 1

    def test_unsubscribing_an_unregistered_handler_is_a_no_op(self) -> None:
        bus = InProcessEventBus()

        async def handler(event: Event) -> None: ...

        bus.unsubscribe(COWORK_PATTERN, handler)  # must not raise

    def test_subscribing_the_same_handler_twice_does_not_double_deliver(self) -> None:
        bus = InProcessEventBus()

        async def handler(event: Event) -> None: ...

        bus.subscribe(COWORK_PATTERN, handler)
        bus.subscribe(COWORK_PATTERN, handler)
        assert bus.subscription_count() == 1


class TestIdempotency:
    async def test_republishing_one_event_id_delivers_once(self) -> None:
        # §20: repeated delivery must not produce duplicate side effects,
        # enforced using the event ID.
        bus = InProcessEventBus()
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_id)

        bus.subscribe(COWORK_PATTERN, handler)
        event = _event()
        await bus.publish(event)
        await bus.publish(event)
        await bus.publish(event)
        assert len(seen) == 1

    async def test_dispatch_bypasses_the_idempotency_record(self) -> None:
        # dispatch() is the delivery mechanism a redelivery path reuses;
        # publish() is the guarded entry point.
        bus = InProcessEventBus()
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_id)

        bus.subscribe(COWORK_PATTERN, handler)
        event = _event()
        await bus.publish(event)
        await bus.dispatch(event)
        assert len(seen) == 2


class TestFailureIsolation:
    async def test_one_raising_subscriber_does_not_stop_the_others(self) -> None:
        # §21/§25: the failure of one subscriber must not interrupt others.
        bus = InProcessEventBus()
        survivors: list[str] = []

        async def explodes(event: Event) -> None:
            raise RuntimeError("subscriber bug")

        async def healthy(event: Event) -> None:
            survivors.append(event.event_type)

        bus.subscribe(CoworkEvent.TASK_CREATED, explodes)
        bus.subscribe(COWORK_PATTERN, healthy)

        await bus.publish(_event(CoworkEvent.TASK_CREATED))
        assert survivors == ["cowork.task.created"]

    async def test_publish_does_not_raise_when_a_subscriber_fails(self) -> None:
        # A publisher is inside a board transition; a subscriber's bug
        # must not become the board's failure.
        bus = InProcessEventBus()

        async def explodes(event: Event) -> None:
            raise RuntimeError("subscriber bug")

        bus.subscribe(COWORK_PATTERN, explodes)
        await bus.publish(_event())  # must not raise

    async def test_a_later_publish_still_works_after_a_subscriber_failed(self) -> None:
        bus = InProcessEventBus()
        seen: list[str] = []

        async def explodes(event: Event) -> None:
            raise RuntimeError("boom")

        async def healthy(event: Event) -> None:
            seen.append(event.event_type)

        bus.subscribe(COWORK_PATTERN, explodes)
        bus.subscribe(COWORK_PATTERN, healthy)
        await bus.publish(_event(CoworkEvent.TASK_CREATED))
        await bus.publish(_event(CoworkEvent.TASK_COMPLETED))
        assert seen == ["cowork.task.created", "cowork.task.completed"]


class TestEventCatalogue:
    def test_the_catalogue_matches_the_specified_event_names(self) -> None:
        # COWORK_ZONE.md §9's Zone and Board categories verbatim. Written
        # as literals so a rename in the enum fails here rather than
        # silently changing the wire contract.
        assert {member.value for member in CoworkEvent} == {
            "cowork.zone.started",
            "cowork.zone.paused",
            "cowork.zone.killed",
            "cowork.zone.health_degraded",
            "cowork.task.created",
            "cowork.task.claimed",
            "cowork.task.completed",
            "cowork.task.failed",
            "cowork.task.escalated",
            "cowork.task.lease_expired",
        }

    def test_every_event_name_is_matched_by_the_cowork_pattern(self) -> None:
        # The UI subscribes to this one pattern; an event outside it would
        # never reach the timeline.
        prefix = COWORK_PATTERN.rstrip("*")
        assert all(member.value.startswith(prefix) for member in CoworkEvent)
