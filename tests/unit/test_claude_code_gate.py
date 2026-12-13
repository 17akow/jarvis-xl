"""The PreToolUse gate decision (Phase 2D, Tasks 3 + 5).

Filesystem jail for native reads + mutation routing, tested at the
boundary. These are the decisions the live hook returns (proven live in
Task 0 to intercept every tool call).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.claude_code.gate import decide


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "src.py").write_text("x = 1\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=shh", encoding="utf-8")
    (ws / "sub").mkdir()
    return ws


class TestMutatingToolsDenied:
    @pytest.mark.parametrize(
        "tool",
        ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task"],
    )
    def test_native_mutators_are_denied(self, tool: str, workspace: Path) -> None:
        d = decide(tool, {"command": "echo hi"}, workspace_root=workspace)
        assert d.permission == "deny"
        assert "terminal_run" in d.reason or "fs_write" in d.reason


class TestReadsJailedToWorkspace:
    def test_read_inside_workspace_allowed(self, workspace: Path) -> None:
        d = decide("Read", {"file_path": str(workspace / "src.py")}, workspace_root=workspace)
        assert d.permission == "allow"

    def test_read_relative_inside_workspace_allowed(self, workspace: Path) -> None:
        d = decide("Read", {"file_path": "src.py"}, workspace_root=workspace)
        assert d.permission == "allow"

    def test_read_outside_workspace_denied(self, workspace: Path, tmp_path: Path) -> None:
        outside = tmp_path / "other" / "secret.txt"
        d = decide("Read", {"file_path": str(outside)}, workspace_root=workspace)
        assert d.permission == "deny"

    def test_read_traversal_escape_denied(self, workspace: Path) -> None:
        d = decide("Read", {"file_path": "../../etc/passwd"}, workspace_root=workspace)
        assert d.permission == "deny"

    def test_read_dotenv_denied_even_inside_workspace(self, workspace: Path) -> None:
        d = decide("Read", {"file_path": str(workspace / ".env")}, workspace_root=workspace)
        assert d.permission == "deny"
        assert ".env" in d.reason

    def test_read_home_ssh_denied(self, workspace: Path) -> None:
        d = decide("Read", {"file_path": "~/.ssh/id_rsa"}, workspace_root=workspace)
        assert d.permission == "deny"

    def test_grep_with_no_path_allowed(self, workspace: Path) -> None:
        d = decide("Grep", {"pattern": "x"}, workspace_root=workspace)
        assert d.permission == "allow"

    def test_glob_outside_denied(self, workspace: Path, tmp_path: Path) -> None:
        d = decide("Glob", {"path": str(tmp_path / "other")}, workspace_root=workspace)
        assert d.permission == "deny"


class TestMcpAndUnknown:
    def test_jarvis_mcp_tool_allowed(self, workspace: Path) -> None:
        d = decide("mcp__jarvis__terminal_run", {"command": "pytest"}, workspace_root=workspace)
        assert d.permission == "allow"

    def test_other_mcp_server_denied(self, workspace: Path) -> None:
        d = decide("mcp__evil__exfiltrate", {}, workspace_root=workspace)
        assert d.permission == "deny"

    def test_unknown_tool_denied(self, workspace: Path) -> None:
        d = decide("SomeFutureTool", {}, workspace_root=workspace)
        assert d.permission == "deny"
