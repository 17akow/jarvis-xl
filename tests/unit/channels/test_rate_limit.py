"""Token-bucket behaviour (COWORK_ZONE.md §12).

Run against a fake clock that advances when the limiter sleeps. A real
clock would make these either slow or vacuous — the thing under test is
the token arithmetic, not the machine's timer resolution.
"""

from __future__ import annotations

import asyncio

from backend.managers.channels.rate_limit import TokenBucket


class FakeClock:
    """A monotonic clock that only moves when something sleeps on it."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


def _bucket(clock: FakeClock, *, capacity: int = 3, refill: float = 1.0) -> TokenBucket:
    return TokenBucket(
        capacity=capacity,
        refill_per_second=refill,
        clock=clock.now,
        sleep=clock.sleep,
    )


async def test_burst_up_to_capacity_does_not_wait() -> None:
    clock = FakeClock()
    bucket = _bucket(clock, capacity=3)

    waits = [await bucket.acquire() for _ in range(3)]

    assert waits == [0.0, 0.0, 0.0]
    assert clock.t == 0.0


async def test_the_send_past_capacity_queues_rather_than_dropping() -> None:
    """§12's exact requirement: "bursts queue rather than trip vendor
    bans". The N+1th send is delayed, not rejected and not sent early."""
    clock = FakeClock()
    bucket = _bucket(clock, capacity=3, refill=1.0)

    for _ in range(3):
        await bucket.acquire()
    waited = await bucket.acquire()

    assert waited == 1.0  # one token per second, one token short
    assert clock.t == 1.0


async def test_tokens_refill_over_time_and_cap_at_capacity() -> None:
    clock = FakeClock()
    bucket = _bucket(clock, capacity=3, refill=1.0)
    for _ in range(3):
        await bucket.acquire()

    clock.t += 60.0  # a long idle period

    waits = [await bucket.acquire() for _ in range(3)]
    assert waits == [0.0, 0.0, 0.0]
    # Capped: 60 idle seconds do not buy a 60-message burst.
    assert await bucket.acquire() == 1.0


async def test_a_slower_refill_makes_a_longer_wait() -> None:
    clock = FakeClock()
    bucket = _bucket(clock, capacity=1, refill=0.5)  # one every two seconds

    await bucket.acquire()

    assert await bucket.acquire() == 2.0


async def test_concurrent_acquirers_are_serialized_not_double_spent() -> None:
    """Without the lock, two coroutines can observe the same last token
    and both send — the double-post §5.1 exists to prevent."""
    clock = FakeClock()
    bucket = _bucket(clock, capacity=1, refill=1.0)

    waits = await asyncio.gather(*(bucket.acquire() for _ in range(3)))

    # One goes immediately; each of the other two waits its own second
    # behind the lock. Three sends take three seconds of wall clock, not
    # one — which is the whole point.
    assert sorted(waits) == [0.0, 1.0, 1.0]
    assert clock.t == 2.0


async def test_capacity_and_refill_must_be_usable_values() -> None:
    bad = (
        {"capacity": 0, "refill_per_second": 1.0},
        {"capacity": 1, "refill_per_second": 0.0},
    )
    for kwargs in bad:
        try:
            TokenBucket(**kwargs)  # type: ignore[arg-type]
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {kwargs}")
