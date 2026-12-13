"""Vault sync: the index follows the vault, not the other way round.

The bug this closes was found by running the thing, not by reading it:
four Profile notes sat in the vault while the index held two documents,
because nothing indexed a note the OWNER wrote. Everything here is
hermetic — a fake IKnowledge, no timers to wait on.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.core.interfaces import IndexResult
from backend.services.vault_sync import VaultSync


class _FakeKnowledge:
    def __init__(self, *, indexed: int = 0, deleted: int = 0, boom: bool = False) -> None:
        self.calls: list[str] = []
        self._indexed = indexed
        self._deleted = deleted
        self._boom = boom

    async def index_vault(self, vault_name: str) -> IndexResult:
        self.calls.append(vault_name)
        if self._boom:
            raise RuntimeError("qdrant is unreachable")
        return IndexResult(
            vault_name=vault_name,
            documents_scanned=self._indexed + self._deleted,
            documents_indexed=self._indexed,
            documents_unchanged=0,
            documents_deleted=self._deleted,
            chunks_written=self._indexed,
        )


@pytest.fixture
def one_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "backend.security.vaults.VAULT_REGISTRY", {"obsidian": "/tmp/x"}, raising=True
    )


class TestItPicksUpWhatTheOwnerWrote:
    async def test_a_sweep_indexes_every_registered_vault(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "backend.security.vaults.VAULT_REGISTRY",
            {"obsidian": "/tmp/a", "work": "/tmp/b"},
            raising=True,
        )
        knowledge = _FakeKnowledge(indexed=3)

        changed = await VaultSync(knowledge).sync_once()  # type: ignore[arg-type]

        assert sorted(knowledge.calls) == ["obsidian", "work"]
        assert changed == 6  # three documents in each

    async def test_deletions_count_as_changes(self, one_vault: None) -> None:
        """A note the owner deleted in Obsidian must leave the index too,
        and that is a change worth reporting."""
        knowledge = _FakeKnowledge(indexed=0, deleted=2)
        assert await VaultSync(knowledge).sync_once() == 2  # type: ignore[arg-type]

    async def test_an_unchanged_vault_reports_no_changes(self, one_vault: None) -> None:
        knowledge = _FakeKnowledge(indexed=0, deleted=0)
        assert await VaultSync(knowledge).sync_once() == 0  # type: ignore[arg-type]


class TestItRunsOnStartAndKeepsRunning:
    async def test_starting_sweeps_without_waiting_for_the_interval(
        self, one_vault: None
    ) -> None:
        knowledge = _FakeKnowledge(indexed=1)
        sync = VaultSync(knowledge, interval_s=3600, startup_delay_s=0)  # type: ignore[arg-type]

        await sync.start()
        await asyncio.sleep(0.05)
        try:
            assert knowledge.calls == ["obsidian"], "the startup sweep never ran"
        finally:
            await sync.stop()

    async def test_it_keeps_sweeping_on_the_interval(self, one_vault: None) -> None:
        knowledge = _FakeKnowledge(indexed=1)
        sync = VaultSync(knowledge, interval_s=0.01, startup_delay_s=0)  # type: ignore[arg-type]

        await sync.start()
        await asyncio.sleep(0.1)
        await sync.stop()

        assert len(knowledge.calls) > 2, "the periodic sweep stopped after the first run"

    async def test_stopping_is_clean_and_idempotent(self, one_vault: None) -> None:
        sync = VaultSync(_FakeKnowledge(), interval_s=0.01, startup_delay_s=0)  # type: ignore[arg-type]
        await sync.start()
        await sync.stop()
        await sync.stop()
        assert sync.status()["running"] is False

    async def test_starting_twice_does_not_start_two_loops(self, one_vault: None) -> None:
        knowledge = _FakeKnowledge()
        sync = VaultSync(knowledge, interval_s=3600, startup_delay_s=0)  # type: ignore[arg-type]
        await sync.start()
        await sync.start()
        await asyncio.sleep(0.05)
        try:
            assert len(knowledge.calls) == 1
        finally:
            await sync.stop()


class TestFailureLeavesTheAssistantWorking:
    async def test_a_failing_index_does_not_raise(self, one_vault: None) -> None:
        """Stale knowledge beats a dead startup."""
        sync = VaultSync(_FakeKnowledge(boom=True))  # type: ignore[arg-type]
        assert await sync.sync_once() == 0
        assert sync.status()["last_error"]

    async def test_a_later_success_clears_the_error(self, one_vault: None) -> None:
        knowledge = _FakeKnowledge(boom=True)
        sync = VaultSync(knowledge)  # type: ignore[arg-type]
        await sync.sync_once()
        assert sync.status()["last_error"]

        knowledge._boom = False  # noqa: SLF001 - simulating the store coming back
        await sync.sync_once()
        assert sync.status()["last_error"] is None

    async def test_one_broken_vault_does_not_stop_the_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "backend.security.vaults.VAULT_REGISTRY",
            {"good": "/tmp/a", "bad": "/tmp/b"},
            raising=True,
        )

        class _OneBadVault(_FakeKnowledge):
            async def index_vault(self, vault_name: str) -> IndexResult:
                self.calls.append(vault_name)
                if vault_name == "bad":
                    raise RuntimeError("this one is broken")
                return IndexResult(
                    vault_name=vault_name,
                    documents_scanned=1,
                    documents_indexed=1,
                    documents_unchanged=0,
                    documents_deleted=0,
                    chunks_written=1,
                )

        knowledge = _OneBadVault()
        changed = await VaultSync(knowledge).sync_once()  # type: ignore[arg-type]

        assert sorted(knowledge.calls) == ["bad", "good"]
        assert changed == 1, "the healthy vault should still have been indexed"

    async def test_no_registered_vaults_is_not_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("backend.security.vaults.VAULT_REGISTRY", {}, raising=True)
        assert await VaultSync(_FakeKnowledge()).sync_once() == 0  # type: ignore[arg-type]
