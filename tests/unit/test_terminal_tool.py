"""Terminal tool through the Tool Manager (Phase 2B2, Task 3/5): the
cross-cutting security cases — credential blocklist THROUGH a command,
workspace containment through a command, git-push-main un-approvable,
non-allowlisted refused, metacharacter refused, timeout, and output
redaction — all exercised through the real governance path (policy ->
approval -> audit -> sandbox).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.core.interfaces import ToolApprovalRequest
from backend.managers.tool_manager import ToolManager
from backend.security.audit import AuditLog
from backend.tools.terminal import TerminalTool


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "hello.txt").write_text("hi there", encoding="utf-8")
    (ws / ".env").write_text("SECRET=shh", encoding="utf-8")
    # Register only this temp workspace (isolates the test from real projects).
    monkeypatch.setattr("backend.security.workspaces.PROJECT_REGISTRY", {"proj": ws}, raising=True)
    return ws


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit.log"


@pytest.fixture
def manager(workspace: Path, audit_path: Path) -> ToolManager:
    return ToolManager(tools={"terminal": TerminalTool()}, audit_log=AuditLog(audit_path))


def _audit(audit_path: Path) -> list[dict[str, object]]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text().splitlines()]


async def _approve(_req: ToolApprovalRequest) -> bool:
    return True


def _run(command: str) -> dict[str, object]:
    return {"workspace": "proj", "command": command}


class TestRunsAllowedCommand:
    @pytest.mark.asyncio
    async def test_echo_runs_no_approval(self, manager: ToolManager, audit_path: Path) -> None:
        env = await manager.invoke("terminal", "run", _run("echo hi there"))
        assert env["status"] == "success"
        assert env["result"]["stdout"].strip() == "hi there"  # type: ignore[index]
        assert _audit(audit_path)[-1]["decision"] == "allow"

    @pytest.mark.asyncio
    async def test_cat_allowed_file(self, manager: ToolManager) -> None:
        env = await manager.invoke("terminal", "run", _run("cat hello.txt"))
        assert env["status"] == "success"
        assert "hi there" in env["result"]["stdout"]  # type: ignore[index]


class TestCredentialBlocklistThroughCommand:
    @pytest.mark.asyncio
    async def test_cat_env_is_blocked_even_though_cat_is_allowed(
        self, manager: ToolManager, audit_path: Path
    ) -> None:
        env = await manager.invoke("terminal", "run", _run("cat .env"), approval_callback=_approve)
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]
        assert _audit(audit_path)[-1]["decision"] == "blocked"

    @pytest.mark.asyncio
    async def test_cat_home_ssh_is_blocked(self, manager: ToolManager) -> None:
        env = await manager.invoke("terminal", "run", _run("cat ~/.ssh/id_rsa"))
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]


class TestContainmentThroughCommand:
    @pytest.mark.asyncio
    async def test_path_arg_outside_workspace_is_blocked(self, manager: ToolManager) -> None:
        env = await manager.invoke("terminal", "run", _run("cat ../../etc/passwd"))
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]


class TestGitPushMainUnapprovable:
    @pytest.mark.asyncio
    async def test_push_main_denied_even_with_approving_callback(
        self, manager: ToolManager, audit_path: Path
    ) -> None:
        calls = 0

        async def counting(_req: ToolApprovalRequest) -> bool:
            nonlocal calls
            calls += 1
            return True

        env = await manager.invoke(
            "terminal", "run", _run("git push origin main"), approval_callback=counting
        )
        assert env["status"] == "error"
        assert calls == 0  # never even asked — blocked is un-approvable
        assert _audit(audit_path)[-1]["decision"] == "blocked"

    @pytest.mark.asyncio
    async def test_push_feature_requires_approval(self, manager: ToolManager) -> None:
        # No callback -> REQUIRE_APPROVAL becomes a denial (fail secure);
        # the command never runs (and there's no remote anyway).
        env = await manager.invoke("terminal", "run", _run("git push origin my-feature"))
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]


class TestRefusals:
    @pytest.mark.asyncio
    async def test_non_allowlisted_program_refused(self, manager: ToolManager) -> None:
        env = await manager.invoke("terminal", "run", _run("curl http://example.com"))
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]

    @pytest.mark.asyncio
    async def test_shell_injection_refused(self, manager: ToolManager) -> None:
        env = await manager.invoke("terminal", "run", _run("ls ; rm -rf x"))
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]


class TestTimeout:
    @pytest.mark.asyncio
    async def test_slow_command_times_out(
        self, manager: ToolManager, monkeypatch: pytest.MonkeyPatch, audit_path: Path
    ) -> None:
        monkeypatch.setattr("backend.tools.terminal._TIMEOUT_SECONDS", 0.5)
        env = await manager.invoke("terminal", "run", _run("sleep 30"))
        assert env["status"] == "error"
        assert env["error"]["type"] == "Timeout"  # type: ignore[index]
        assert _audit(audit_path)[-1]["outcome"] == "error"


class TestOutputRedaction:
    @pytest.mark.asyncio
    async def test_command_output_secret_is_redacted(
        self, manager: ToolManager, workspace: Path
    ) -> None:
        import backend.core.logging as core_logging

        (workspace / "leak.txt").write_text("token=CMD-SECRET-42 end", encoding="utf-8")
        core_logging._known_secrets.clear()
        core_logging.register_secret("CMD-SECRET-42")
        try:
            env = await manager.invoke("terminal", "run", _run("cat leak.txt"))
        finally:
            core_logging._known_secrets.clear()

        assert "CMD-SECRET-42" not in env["result"]["stdout"]  # type: ignore[index]
        assert "***REDACTED***" in env["result"]["stdout"]  # type: ignore[index]
