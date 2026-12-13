"""Surface locks — at most one agent writing to an external surface.

COWORK_ZONE.md §5.3. A ``surface_key`` names an external surface the
zone can write to: ``ig:thread:{thread_id}`` for one DM conversation,
``ig:account:publish`` for the account's publishing endpoint,
``tg:chat:{chat_id}`` for a Telegram chat. Any action touching that
surface must hold its lock or receive ``SurfaceBusy``.

**Why this is not a task lease.** A lease says "this task is mine". A
surface lock says "this *external resource* is mine". They are different
scopes on purpose: one task may touch several surfaces, and two
different tasks may contend for one surface. §5.1's failure — a Story
publish and a burst of DM replies tripping the same vendor rate window,
or a retried webhook producing two replies to one message — is a
surface-level collision that a per-task lease cannot see.

**Never blocks.** Acquisition returns ``SurfaceBusy`` immediately rather
than waiting. A worker that blocks on a lock stops heartbeating its own
task lease, so waiting here would trade a fast, visible refusal for a
slow, invisible one that eventually expires the worker's lease and
returns its task to the queue. Refusing lets the caller decide: retry
with backoff, escalate, or drop.

**TTL-bounded.** A holder that crashes must not own an external surface
forever. Past its TTL the lock is takeable by anyone, on the same
reasoning as the task lease.

**Not PostgreSQL advisory locks**, despite §5.3's wording — see the note
in ``repositories/locks.py`` and migration 5. Advisory locks are
session-scoped, untimed, invisible to queries and lost on disconnect,
so they cannot provide the TTL-bounded, observable, restart-surviving
behaviour §5.3 itself asks for. The §10 table can.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from backend.core.result import ErrorResult, Ok, Result
from backend.managers.cowork.models import CoworkErrorCode, SurfaceLock
from backend.managers.cowork.repositories.locks import SurfaceLockRepository

logger = logging.getLogger(__name__)

DEFAULT_SURFACE_LOCK_SECONDS = 120
"""TTL for a surface lock.

§5.3 requires locks be "TTL-bounded" without naming a value. Matched to
the task lease default (§5.2's 120s) on purpose: a lock is held for the
duration of an action inside a leased task, so a lock outliving the
lease that motivated it would strand the surface for a worker that is
already gone.
"""


def surface_busy(surface_key: str, holder: SurfaceLock) -> ErrorResult:
    """The ``SurfaceBusy`` outcome of §5.3.

    An ``ErrorResult``, not an exception: §4 requires expected failures
    to be returned. Contention is entirely expected — it is the lock
    working.

    The current holder and its deadline are reported so a caller can log
    *who* is holding a surface and for how long. A bare "busy" turns
    every contention question into a database session.
    """
    return ErrorResult(
        code=CoworkErrorCode.SURFACE_BUSY,
        message=f"surface {surface_key!r} is held by {holder.holder_agent!r}",
        details={
            "surface_key": surface_key,
            "holder_agent": holder.holder_agent,
            "expires_at": holder.expires_at.isoformat(),
        },
    )


class SurfaceLockManager:
    """Acquires, releases and reports TTL-bounded surface locks."""

    def __init__(
        self,
        locks: SurfaceLockRepository,
        *,
        ttl_seconds: int = DEFAULT_SURFACE_LOCK_SECONDS,
    ) -> None:
        self._locks = locks
        self._ttl_seconds = ttl_seconds

    @property
    def ttl_seconds(self) -> int:
        return self._ttl_seconds

    async def acquire(
        self,
        surface_key: str,
        *,
        zone_id: str,
        agent_id: str,
        ttl_seconds: int | None = None,
    ) -> Result[SurfaceLock]:
        """Take the lock, or return ``SurfaceBusy``. Never waits.

        Re-entrant for the same holder: an agent that already owns the
        key refreshes its TTL instead of being refused by itself. The
        alternative — treating self-contention as busy — would make any
        agent that touches one surface twice in a task deadlock against
        itself.
        """
        lock, acquired = await self._locks.try_acquire(
            surface_key=surface_key,
            zone_id=zone_id,
            holder_agent=agent_id,
            ttl_seconds=ttl_seconds if ttl_seconds is not None else self._ttl_seconds,
        )
        if not acquired:
            logger.info(
                "surface busy",
                extra={
                    "event": "CoworkSurfaceBusy",
                    "surface_key": surface_key,
                    "requested_by": agent_id,
                    "held_by": lock.holder_agent,
                },
            )
            return surface_busy(surface_key, lock)
        return Ok(lock)

    async def release(self, surface_key: str, agent_id: str) -> Result[bool]:
        """Release a lock this agent holds.

        ``Ok(False)`` means the agent did not hold it — already expired
        and taken over, or never acquired. Not an error: a worker
        releasing in a ``finally`` after losing its lease is doing the
        right thing, and should not have to distinguish the cases.
        """
        return Ok(await self._locks.release(surface_key, agent_id))

    async def held(self, zone_id: str) -> tuple[SurfaceLock, ...]:
        """Currently-held, unexpired locks — for status and the UI."""
        return await self._locks.list_held(zone_id)

    async def purge_expired(self) -> int:
        """Housekeeping. Correctness never depends on this running."""
        return await self._locks.purge_expired()

    @asynccontextmanager
    async def hold(
        self,
        surface_key: str,
        *,
        zone_id: str,
        agent_id: str,
        ttl_seconds: int | None = None,
    ) -> AsyncIterator[Result[SurfaceLock]]:
        """Hold a lock for the duration of a block, releasing on exit.

        Yields the ``Result`` rather than raising on contention, so the
        caller handles ``SurfaceBusy`` as a value:

            async with locks.hold(key, zone_id=z, agent_id=a) as held:
                if isinstance(held, ErrorResult):
                    return held
                ...

        Release happens in a ``finally``, so an exception inside the
        block frees the surface rather than leaving it locked until the
        TTL lapses.
        """
        acquired = await self.acquire(
            surface_key, zone_id=zone_id, agent_id=agent_id, ttl_seconds=ttl_seconds
        )
        try:
            yield acquired
        finally:
            if isinstance(acquired, Ok):
                await self.release(surface_key, agent_id)
