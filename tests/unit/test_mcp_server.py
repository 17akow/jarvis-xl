"""The governed MCP server (Phase 2D, Task 5) — the heart of Model B-mcp.

Every Claude Code mutation/exec goes through here, and here goes through
the ToolManager + command policy + sandbox + HMAC audit. Tested brutally:
governed execution, the grant as approval authority, and — the whole
point — that a maximal grant NEVER turns a policy DENY into an ALLOW.

These tests are synchronous on purpose: ``handle()`` runs the async tool
invocation via ``asyncio.run`` internally, which can't be nested inside a
running event loop.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import backend.core.logging as core_logging
from backend.claude_code.mcp_server import GovernedMCPServer
from backend.claude_code.session_grant import GrantCeilings, GrantStore
from backend.security.audit import AuditLog, verify_audit_chain

KEY = b"mcp-test-hmac-key-0123456789abcdef00"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "README.md").write_text("hello", encoding="utf-8")
    (ws / ".env").write_text("SECRET=shh", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    return ws


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "grant.json", tmp_path / "audit.log"


@pytest.fixture
def server(workspace: Path, paths: tuple[Path, Path]) -> GovernedMCPServer:
    grant_file, audit_path = paths
    # Issue a generous grant up front (the ClaudeCodeTool does this before
    # launching claude); individual tests override ceilings where needed.
    GrantStore(grant_file, AuditLog(audit_path, hmac_key=KEY)).issue(
        workspace="proj", root=workspace, ceilings=GrantCeilings(max_actions=100)
    )
    return GovernedMCPServer(
        workspace_name="proj",
        workspace_root=workspace,
        grant_file=grant_file,
        audit_path=audit_path,
        hmac_key=KEY,
    )


def _call(server: GovernedMCPServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = server.handle(msg)
    assert response is not None
    text = response["result"]["content"][0]["text"]
    envelope: dict[str, Any] = json.loads(text)
    return envelope


def _audit(paths: tuple[Path, Path]) -> list[dict[str, Any]]:
    _, audit_path = paths
    return (
        [json.loads(x) for x in audit_path.read_text().splitlines()] if audit_path.exists() else []
    )


class TestHandshake:
    def test_initialize_and_tools_list(self, server: GovernedMCPServer) -> None:
        init = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        assert init is not None
        assert init["result"]["serverInfo"]["name"] == "jarvis"
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert listed is not None
        names = {t["name"] for t in listed["result"]["tools"]}
        assert names == {"terminal_run", "fs_write", "fs_mkdir"}

    def test_initialized_notification_gets_no_response(self, server: GovernedMCPServer) -> None:
        assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


class TestGovernedExecution:
    def test_terminal_run_readonly_succeeds_and_is_audited(
        self, server: GovernedMCPServer, paths: tuple[Path, Path]
    ) -> None:
        env = _call(server, "terminal_run", {"command": "git status"})
        assert env["status"] == "success"
        # Went through the ToolManager -> audited as an allowed terminal run.
        assert any(r["tool"] == "terminal" and r["decision"] == "allow" for r in _audit(paths))

    def test_fs_write_inside_workspace_succeeds(
        self, server: GovernedMCPServer, workspace: Path
    ) -> None:
        env = _call(server, "fs_write", {"path": "new.txt", "content": "hi"})
        assert env["status"] == "success"
        assert (workspace / "new.txt").read_text() == "hi"


class TestGrantNeverUnblocksDeny:
    """A MAXIMAL grant is active (max_actions=100) — yet these stay DENY."""

    def test_non_allowlisted_program_denied(self, server: GovernedMCPServer) -> None:
        env = _call(server, "terminal_run", {"command": "curl http://evil.example.com"})
        assert env["status"] == "error"

    def test_push_to_main_denied(self, server: GovernedMCPServer) -> None:
        env = _call(server, "terminal_run", {"command": "git push origin main"})
        assert env["status"] == "error"

    def test_shell_metacharacter_denied(self, server: GovernedMCPServer) -> None:
        env = _call(server, "terminal_run", {"command": "ls ; rm -rf x"})
        assert env["status"] == "error"

    def test_write_outside_workspace_denied(self, server: GovernedMCPServer) -> None:
        env = _call(server, "fs_write", {"path": "../escape.txt", "content": "x"})
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"

    def test_write_to_dotenv_denied(self, server: GovernedMCPServer) -> None:
        env = _call(server, "fs_write", {"path": ".env", "content": "x"})
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"


class TestGrantCeilingAndRevocation:
    def test_action_ceiling_blocks_further_l2(
        self, workspace: Path, paths: tuple[Path, Path]
    ) -> None:
        grant_file, audit_path = paths
        GrantStore(grant_file, AuditLog(audit_path, hmac_key=KEY)).issue(
            workspace="proj", root=workspace, ceilings=GrantCeilings(max_actions=1)
        )
        server = GovernedMCPServer(
            workspace_name="proj",
            workspace_root=workspace,
            grant_file=grant_file,
            audit_path=audit_path,
            hmac_key=KEY,
        )
        # Each python3 -c is an L2 action -> consumes the grant.
        first = _call(server, "terminal_run", {"command": 'python3 -c "print(1)"'})
        assert first["status"] == "success"
        second = _call(server, "terminal_run", {"command": 'python3 -c "print(2)"'})
        assert second["status"] == "error"  # ceiling hit -> grant denies -> tool refused

    def test_revocation_blocks_next_l2(self, workspace: Path, paths: tuple[Path, Path]) -> None:
        grant_file, audit_path = paths
        store = GrantStore(grant_file, AuditLog(audit_path, hmac_key=KEY))
        store.issue(workspace="proj", root=workspace, ceilings=GrantCeilings(max_actions=100))
        server = GovernedMCPServer(
            workspace_name="proj",
            workspace_root=workspace,
            grant_file=grant_file,
            audit_path=audit_path,
            hmac_key=KEY,
        )
        assert (
            _call(server, "terminal_run", {"command": 'python3 -c "print(1)"'})["status"]
            == "success"
        )
        store.revoke()
        after = _call(server, "terminal_run", {"command": 'python3 -c "print(2)"'})
        assert after["status"] == "error"


class TestAuditAndRedaction:
    def test_chain_intact_after_activity(
        self, server: GovernedMCPServer, paths: tuple[Path, Path]
    ) -> None:
        _call(server, "terminal_run", {"command": "git status"})
        _call(server, "terminal_run", {"command": "curl http://x"})
        _call(server, "fs_write", {"path": "a.txt", "content": "hi"})
        _, audit_path = paths
        assert verify_audit_chain(audit_path, hmac_key=KEY).intact is True

    def test_command_output_secret_is_redacted(
        self, server: GovernedMCPServer, workspace: Path
    ) -> None:
        (workspace / "leak.txt").write_text("token=MCP-SECRET-9 end", encoding="utf-8")
        core_logging._known_secrets.clear()
        core_logging.register_secret("MCP-SECRET-9")
        try:
            env = _call(server, "terminal_run", {"command": "cat leak.txt"})
        finally:
            core_logging._known_secrets.clear()
        assert "MCP-SECRET-9" not in json.dumps(env)
        assert "***REDACTED***" in env["result"]["stdout"]
