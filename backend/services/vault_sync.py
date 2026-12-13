"""Keeps the knowledge index in step with what is actually in the vault.

**Without this the brain cannot see the notes it exists for.** Indexing
only ever happened on demand: ``save_note`` indexes what JARVIS itself
writes, and ``index_knowledge`` runs when someone asks for it. Nothing
indexed what the OWNER writes — which is the entire point of pointing at an
Obsidian vault. Notes typed in Obsidian stayed invisible to search and to
automatic context retrieval, so the assistant confidently answered "I don't
have anything on that" about a file sitting in front of the owner.

Verified live before this existed: four Profile notes in the vault, two
documents in the index.

**Startup, then a cadence.** Startup catches everything written while the
process was down, which is most of it. The cadence catches edits made while
it is up — the owner has Obsidian open in the next window, and a brain that
only learns things at boot is not much of one.

**A poll, not a watcher, and that is a deliberate trade.** ``index_vault``
is already incremental: it hashes each document and skips the unchanged, so
a sweep over an unmodified vault is a directory walk and some hashing —
cheap enough to repeat, with no third dependency and no per-platform
file-event code. A watcher would react in milliseconds instead of minutes;
nothing here needs that, and the failure modes of file-system events
(missed edits, editors that write via rename, recursion limits) are worse
than a few minutes of staleness. If the vault ever grows enough for the
sweep to matter, that is the moment to reach for a watcher — not before.

**Never fatal, never noisy.** A sync failure leaves the previous index in
place and logs; the assistant keeps working with slightly stale knowledge,
which is the same degradation every other optional subsystem here applies.
Only real changes are logged, so an idle vault produces no output at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from backend.core.interfaces import IKnowledge
from backend.security.vaults import registered_vault_names

logger = logging.getLogger(__name__)

#: How often to re-sweep. Minutes rather than seconds: the sweep exists to
#: catch a note the owner wrote a moment ago in the next window, and five
#: minutes is under the time it takes to write one and then ask about it.
DEFAULT_INTERVAL_S = 300.0

#: Wait before the FIRST sweep, so it does not compete with model loading
#: and the initial HUD polling during startup.
_STARTUP_DELAY_S = 2.0


class VaultSync:
    """Indexes every registered vault on start, then on a cadence."""

    def __init__(
        self,
        knowledge: IKnowledge,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        startup_delay_s: float = _STARTUP_DELAY_S,
    ) -> None:
        self._knowledge = knowledge
        self._interval_s = interval_s
        self._startup_delay_s = startup_delay_s
        self._task: asyncio.Task[None] | None = None
        self._sweeps = 0
        self._documents_indexed = 0
        self._last_error: str | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())
        logger.info("vault sync started", extra={"event": "VaultSyncStarted"})

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        logger.info("vault sync stopped", extra={"event": "VaultSyncStopped"})

    async def _run(self) -> None:
        await asyncio.sleep(self._startup_delay_s)
        while True:
            await self.sync_once()
            await asyncio.sleep(self._interval_s)

    async def sync_once(self) -> int:
        """Sweep every registered vault. Returns documents (re-)indexed.

        Public so a caller can force a sweep — and so the tests can drive
        one without waiting on a timer.
        """
        total = 0
        for vault in registered_vault_names():
            try:
                result = await self._knowledge.index_vault(vault)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - stale knowledge beats no assistant
                self._last_error = str(exc)
                logger.warning(
                    "vault sync failed; keeping the previous index",
                    extra={"event": "VaultSyncFailed", "vault": vault, "error": str(exc)},
                )
                continue

            self._last_error = None
            changed = result.documents_indexed + result.documents_deleted
            total += changed
            # Silent when nothing moved: this runs every few minutes
            # forever, and a log line per sweep would bury everything else.
            if changed:
                logger.info(
                    "vault changes picked up",
                    extra={
                        "event": "VaultSynced",
                        "vault": vault,
                        "indexed": result.documents_indexed,
                        "deleted": result.documents_deleted,
                        "unchanged": result.documents_unchanged,
                    },
                )
        self._sweeps += 1
        self._documents_indexed += total
        return total

    def status(self) -> dict[str, Any]:
        return {
            "running": self._task is not None and not self._task.done(),
            "interval_s": self._interval_s,
            "sweeps": self._sweeps,
            "documents_indexed": self._documents_indexed,
            "vaults": list(registered_vault_names()),
            "last_error": self._last_error,
        }
