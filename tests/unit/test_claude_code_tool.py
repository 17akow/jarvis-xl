"""The ClaudeCodeTool (Phase 2D, Task 5) through the real Tool Manager,
with a fake runner (no real ``claude``). Proves: L3 requires approval;
on approval a grant is issued then revoked; the summary is structured and
redacted; an unknown workspace is refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import backend.core.logging as core_logging
from backend.claude_code.runner import ClaudeCodeRunner, ClaudeRunConfig, ClaudeRunResult
from backend.claude_code.session_grant import GrantCeilings
from backend.core.interfaces import ToolApprovalRequest
from backend.managers.tool_manager import ToolManager
from backend.security.audit import AuditLog
from backend.tools.claude_code import ClaudeCodeTool


class _FakeRunner(ClaudeCodeRunner):
    def __init__(self, result: ClaudeRunResult) -> None:
        self._result = result
        self.seen: ClaudeRunConfig | None = None

    async def run(self, config: ClaudeRunConfig) -> ClaudeRunResult:
        self.seen = config
        return self._result


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "demo"
    ws.mkdir()
    monkeypatch.setattr(
        "backend.security.workspaces.PROJECT_REGISTRY", {"demo": ws}, raising=True
    )
    return ws


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit.log"


def _tool(
    tmp_path: Path, audit_path: Path, result: ClaudeRunResult
) -> tuple[ClaudeCodeTool, _FakeRunner]:
    runner = _FakeRunner(result)
    tool = ClaudeCodeTool(
        runner=runner,
        audit_log=AuditLog(audit_path),
        audit_path=audit_path,
        grant_file=tmp_path / "grant.json",
        ceilings=GrantCeilings(max_actions=5),
    )
    return tool, runner


async def _approve(_req: ToolApprovalRequest) -> bool:
    return True


def _audit(audit_path: Path) -> list[dict]:
    return (
        [json.loads(x) for x in audit_path.read_text().splitlines()] if audit_path.exists() else []
    )


class TestApprovalGating:
    @pytest.mark.asyncio
    async def test_l3_without_callback_is_refused(
        self, workspace: Path, tmp_path: Path, audit_path: Path
    ) -> None:
        tool, _ = _tool(tmp_path, audit_path, ClaudeRunResult(summary="done"))
        mgr = ToolManager(tools={"claude_code": tool}, audit_log=AuditLog(audit_path))
        env = await mgr.invoke("claude_code", "run", {"workspace": "demo", "task": "fix"})
        assert env["status"] == "error"  # L3 needs approval; no callback -> denied

    @pytest.mark.asyncio
    async def test_unknown_workspace_refused(
        self, workspace: Path, tmp_path: Path, audit_path: Path
    ) -> None:
        tool, _ = _tool(tmp_path, audit_path, ClaudeRunResult())
        mgr = ToolManager(tools={"claude_code": tool}, audit_log=AuditLog(audit_path))
        env = await mgr.invoke(
            "claude_code", "run", {"workspace": "nope", "task": "fix"}, approval_callback=_approve
        )
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"


class TestGovernedRun:
    @pytest.mark.asyncio
    async def test_approved_run_issues_grant_and_returns_structured_summary(
        self, workspace: Path, tmp_path: Path, audit_path: Path
    ) -> None:
        result = ClaudeRunResult(
            commands_run=["pytest -q"],
            files_changed=["src/app.py", "src/app.py"],
            summary="Fixed 2 errors.",
            action_count=3,
            exit_code=0,
        )
        tool, runner = _tool(tmp_path, audit_path, result)
        mgr = ToolManager(tools={"claude_code": tool}, audit_log=AuditLog(audit_path))
        env = await mgr.invoke(
            "claude_code",
            "run",
            {"workspace": "demo", "task": "fix the errors"},
            approval_callback=_approve,
        )
        assert env["status"] == "success"
        data = env["result"]
        assert data["workspace"] == "demo"
        assert data["files_changed"] == ["src/app.py"]  # de-duped + sorted
        assert data["commands_run"] == ["pytest -q"]
        assert data["summary"] == "Fixed 2 errors."
        # The runner received the session's grant file + workspace scope.
        assert runner.seen is not None
        assert runner.seen.workspace_name == "demo"
        # A grant was issued then revoked (single-session).
        ops = [r["operation"] for r in _audit(audit_path)]
        assert "grant.issue" in ops and "grant.revoke" in ops

    @pytest.mark.asyncio
    async def test_summary_secret_is_redacted(
        self, workspace: Path, tmp_path: Path, audit_path: Path
    ) -> None:
        core_logging._known_secrets.clear()
        core_logging.register_secret("CC-SECRET-7")
        try:
            tool, _ = _tool(
                tmp_path, audit_path, ClaudeRunResult(summary="leaked CC-SECRET-7 oops")
            )
            mgr = ToolManager(tools={"claude_code": tool}, audit_log=AuditLog(audit_path))
            env = await mgr.invoke(
                "claude_code",
                "run",
                {"workspace": "demo", "task": "x"},
                approval_callback=_approve,
            )
        finally:
            core_logging._known_secrets.clear()
        assert "CC-SECRET-7" not in json.dumps(env)


class TestTerminalPushCredential:
    @pytest.mark.asyncio
    async def test_owner_push_uses_credential_path_to_local_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        from backend.tools.terminal import TerminalTool

        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        work = tmp_path / "repo"
        work.mkdir()
        for cmd in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@e.st"],
            ["git", "config", "user.name", "t"],
            ["git", "checkout", "-q", "-b", "feature-x"],
        ):
            subprocess.run(cmd, cwd=work, check=True)
        (work / "f.txt").write_text("hi", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "c"], cwd=work, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=work, check=True)
        monkeypatch.setattr(
            "backend.security.workspaces.PROJECT_REGISTRY", {"repo": work}, raising=True
        )
        # No stored credential for this workspace -> run_git_push runs without
        # injected auth; the file:// remote needs none, so the push succeeds.
        monkeypatch.setattr("backend.tools.terminal.get_push_credential", lambda _ws: None)

        tool = TerminalTool(allow_push_credentials=True)
        mgr = ToolManager(tools={"terminal": tool}, audit_log=AuditLog(tmp_path / "audit.log"))

        async def approve(_req: ToolApprovalRequest) -> bool:
            return True

        env = await mgr.invoke(
            "terminal",
            "run",
            {"workspace": "repo", "command": "git push origin feature-x"},
            approval_callback=approve,
        )
        assert env["status"] == "success"
        assert env["result"]["exit_code"] == 0

    @pytest.mark.asyncio
    async def test_push_to_main_still_denied_with_credentials_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from backend.tools.terminal import TerminalTool

        work = tmp_path / "repo"
        work.mkdir()
        monkeypatch.setattr(
            "backend.security.workspaces.PROJECT_REGISTRY", {"repo": work}, raising=True
        )
        tool = TerminalTool(allow_push_credentials=True)
        mgr = ToolManager(tools={"terminal": tool}, audit_log=AuditLog(tmp_path / "audit.log"))

        calls = 0

        async def approve(_req: ToolApprovalRequest) -> bool:
            nonlocal calls
            calls += 1
            return True

        env = await mgr.invoke(
            "terminal",
            "run",
            {"workspace": "repo", "command": "git push origin main"},
            approval_callback=approve,
        )
        assert env["status"] == "error"
        assert calls == 0  # blocked outright, never even asked
