"""Surface locks: exactly one holder, TTL-bounded, never blocking.

COWORK_ZONE.md §5.3. The §18 exit criterion is "two workers racing for
the same surface_key -> exactly one wins, the other gets SurfaceBusy",
so contention is tested concurrently rather than as two sequential
calls: sequential acquisition would pass even against an implementation
with a check-then-act race in it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.fixtures.cowork_harness import build_zone_config, open_stack

from backend.core.result import ErrorResult, Ok
from backend.managers.cowork.models import CoworkErrorCode

SURFACE = "ig:thread:1234"
PUBLISH = "ig:account:publish"


class TestContention:
    async def test_two_concurrent_claimants_produce_exactly_one_winner(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            first, second = await asyncio.gather(
                stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A"),
                stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="B"),
            )
            winners = [r for r in (first, second) if isinstance(r, Ok)]
            losers = [r for r in (first, second) if isinstance(r, ErrorResult)]

            assert len(winners) == 1
            assert len(losers) == 1
            assert losers[0].code == CoworkErrorCode.SURFACE_BUSY
        finally:
            await stack.close()

    async def test_many_concurrent_claimants_still_produce_one_winner(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            results = await asyncio.gather(
                *(
                    stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id=f"agent-{i}")
                    for i in range(12)
                )
            )
            assert sum(1 for r in results if isinstance(r, Ok)) == 1
            assert all(
                r.code == CoworkErrorCode.SURFACE_BUSY
                for r in results
                if isinstance(r, ErrorResult)
            )
        finally:
            await stack.close()

    async def test_the_refusal_names_the_current_holder(self, tmp_path: Path) -> None:
        # A bare "busy" turns every contention question into a database
        # session; the holder and deadline make it a log line.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="holder")
            refused = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="other")

            assert isinstance(refused, ErrorResult)
            assert refused.details["holder_agent"] == "holder"
            assert refused.details["surface_key"] == SURFACE
            assert "expires_at" in refused.details
        finally:
            await stack.close()

    async def test_different_surfaces_do_not_contend(self, tmp_path: Path) -> None:
        # Locks are per external surface, so a Story publish and a DM
        # reply proceed in parallel -- which is the point of the zone.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            thread = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="inbox")
            publish = await stack.locks.acquire(PUBLISH, zone_id=zone_id, agent_id="content")
            assert isinstance(thread, Ok)
            assert isinstance(publish, Ok)
        finally:
            await stack.close()

    async def test_acquisition_returns_immediately_rather_than_waiting(
        self, tmp_path: Path
    ) -> None:
        # A blocking lock would stop the caller heartbeating its own task
        # lease, converting a fast visible refusal into a slow invisible
        # one. Bound generously so a loaded CI machine does not flake.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="holder")

            loop = asyncio.get_running_loop()
            started = loop.time()
            refused = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="other")
            elapsed = loop.time() - started

            assert isinstance(refused, ErrorResult)
            assert elapsed < 1.0, "acquire() appears to block on a held lock"
        finally:
            await stack.close()


class TestReentrancyAndRelease:
    async def test_the_same_holder_refreshes_rather_than_being_refused(
        self, tmp_path: Path
    ) -> None:
        # An agent touching one surface twice in a task would otherwise
        # deadlock against itself.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            first = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A")
            again = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A")
            assert isinstance(first, Ok)
            assert isinstance(again, Ok)
            assert again.value.expires_at >= first.value.expires_at
        finally:
            await stack.close()

    async def test_only_the_holder_can_release(self, tmp_path: Path) -> None:
        # A late-finishing agent whose lock was taken over must not be
        # able to release the new holder's lock.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A")

            wrong = await stack.locks.release(SURFACE, "B")
            assert isinstance(wrong, Ok)
            assert wrong.value is False
            assert len(await stack.locks.held(zone_id)) == 1

            right = await stack.locks.release(SURFACE, "A")
            assert isinstance(right, Ok)
            assert right.value is True
            assert await stack.locks.held(zone_id) == ()
        finally:
            await stack.close()

    async def test_a_released_lock_is_immediately_available(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A")
            await stack.locks.release(SURFACE, "A")
            taken = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="B")
            assert isinstance(taken, Ok)
            assert taken.value.holder_agent == "B"
        finally:
            await stack.close()

    async def test_hold_releases_even_when_the_block_raises(self, tmp_path: Path) -> None:
        # An exception inside the block must free the surface rather than
        # stranding it until the TTL lapses.
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            try:
                async with stack.locks.hold(SURFACE, zone_id=zone_id, agent_id="A") as held:
                    assert isinstance(held, Ok)
                    raise RuntimeError("agent blew up")
            except RuntimeError:
                pass
            assert await stack.locks.held(zone_id) == ()
        finally:
            await stack.close()

    async def test_hold_yields_the_refusal_instead_of_raising(self, tmp_path: Path) -> None:
        stack = await open_stack(tmp_path, config=build_zone_config(lease_seconds=60))
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A")
            async with stack.locks.hold(SURFACE, zone_id=zone_id, agent_id="B") as held:
                assert isinstance(held, ErrorResult)
                assert held.code == CoworkErrorCode.SURFACE_BUSY
            # B never held it, so exiting the block must not release A's.
            assert len(await stack.locks.held(zone_id)) == 1
        finally:
            await stack.close()


class TestExpiry:
    async def test_an_expired_lock_is_takeable_by_someone_else(self, tmp_path: Path) -> None:
        # A crashed holder must not own an external surface forever --
        # the same "never wedge" property the task lease provides.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(
                SURFACE, zone_id=zone_id, agent_id="crashed", ttl_seconds=1
            )
            await asyncio.sleep(1.2)

            taken = await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="rescuer")
            assert isinstance(taken, Ok)
            assert taken.value.holder_agent == "rescuer"
        finally:
            await stack.close()

    async def test_expired_locks_are_not_reported_as_held(self, tmp_path: Path) -> None:
        # Showing an expired lock in the status panel would misreport the
        # zone as busier than it is.
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A", ttl_seconds=1)
            assert len(await stack.locks.held(zone_id)) == 1
            await asyncio.sleep(1.2)
            assert await stack.locks.held(zone_id) == ()
        finally:
            await stack.close()

    async def test_purge_removes_expired_rows_without_touching_live_ones(
        self, tmp_path: Path
    ) -> None:
        stack = await open_stack(tmp_path)
        try:
            zone_id = stack.manager.zone_id
            await stack.locks.acquire(SURFACE, zone_id=zone_id, agent_id="A", ttl_seconds=1)
            await stack.locks.acquire(PUBLISH, zone_id=zone_id, agent_id="B", ttl_seconds=60)
            await asyncio.sleep(1.2)

            assert await stack.locks.purge_expired() == 1
            remaining = await stack.locks.held(zone_id)
            assert [lock.surface_key for lock in remaining] == [PUBLISH]
        finally:
            await stack.close()
