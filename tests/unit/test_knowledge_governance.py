"""Vault reads are governed, never a bypass (Phase 4): a credential-blocked
file, a symlink escape, and a path-traversal ``doc_path`` are all refused
through the SAME ``PathValidator``/hard blocklist the filesystem tools use
(``backend/security/blocklist.py``), scoped to the registered vault's root.
Mirrors the cross-cutting security cases in ``tests/unit/test_terminal_tool.py``
and ``tests/unit/test_filesystem_tools.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tests.fixtures.knowledge_harness import KnowledgeStack, open_stack, write_note

from backend.managers.knowledge_manager import KnowledgeError


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[KnowledgeStack]:
    s = await open_stack(tmp_path)
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    monkeypatch.setattr(
        "backend.security.vaults.VAULT_REGISTRY", {"vault": root}, raising=True
    )
    return root


class TestCredentialBlocklistAppliesInsideAVault:
    async def test_a_markdown_file_inside_an_ssh_directory_is_skipped(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        # The hard credential blocklist matches on ANY ".ssh" path segment,
        # regardless of extension — a note that happens to live inside a
        # directory named .ssh is refused exactly like a real key would be.
        write_note(vault, ".ssh/notes.md", "# Notes\nsome ssh-adjacent notes")
        write_note(vault, "legit.md", "# Legit\nSafe legitimate content")

        result = await stack.knowledge.index_vault("vault")

        # The legit file still indexes; the blocked one is silently skipped
        # (not a hard crash — a poisoned/forbidden file must not take down
        # the whole vault indexing run).
        assert result.documents_indexed == 1
        hits = await stack.knowledge.search("safe legitimate content")
        assert hits and hits[0].doc_path == "legit.md"

        docs = await stack.db.fetch_all("SELECT doc_path FROM knowledge_documents")
        assert {d["doc_path"] for d in docs} == {"legit.md"}


class TestSymlinkEscape:
    async def test_a_symlinked_markdown_file_escaping_the_vault_is_skipped(
        self, stack: KnowledgeStack, vault: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside.md"
        outside.write_text("# Outside\nthis must never be indexed", encoding="utf-8")

        link = vault / "escape.md"
        link.symlink_to(outside)
        write_note(vault, "legit.md", "# Legit\nSafe legitimate content")

        result = await stack.knowledge.index_vault("vault")

        assert result.documents_indexed == 1  # only the legit file
        docs = await stack.db.fetch_all("SELECT doc_path FROM knowledge_documents")
        assert {d["doc_path"] for d in docs} == {"legit.md"}
        assert await stack.knowledge.search("this must never be indexed") == []


class TestPathTraversalViaIndexDocument:
    async def test_a_traversal_doc_path_is_refused(
        self, stack: KnowledgeStack, vault: Path, tmp_path: Path
    ) -> None:
        secret_outside = tmp_path / "secret.md"
        secret_outside.write_text("# Secret\nnever reachable", encoding="utf-8")

        with pytest.raises(KnowledgeError):
            await stack.knowledge.index_document("vault", "../secret.md")

        docs = await stack.db.fetch_all("SELECT doc_path FROM knowledge_documents")
        assert docs == []

    async def test_a_credential_doc_path_is_refused(
        self, stack: KnowledgeStack, vault: Path
    ) -> None:
        (vault / ".env").write_text("SECRET=shh", encoding="utf-8")
        with pytest.raises(KnowledgeError):
            await stack.knowledge.index_document("vault", ".env")
