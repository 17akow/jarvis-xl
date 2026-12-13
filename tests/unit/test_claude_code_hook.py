"""The PreToolUse gate hook entrypoint (Phase 2D, Task 5), as a real
subprocess — proving the deployed hook fails SECURE.

The gate LOGIC is covered by test_claude_code_gate.py; here we prove the
process wrapper: it reads stdin, honors JARVIS_WORKSPACE_ROOT, and — the
critical property — DENIES on any error (missing scope, bad stdin) rather
than exiting non-zero (which Claude Code treats as "proceed").
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def _run_hook(payload: dict, env_extra: dict[str, str], project_root: Path) -> dict:
    env = {"PYTHONPATH": str(project_root), "PATH": "/usr/bin:/bin"}
    env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "backend.claude_code.hook"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=str(project_root),
    )
    assert (
        proc.returncode == 0
    ), f"hook must exit 0 (fail-secure), got {proc.returncode}: {proc.stderr}"
    return json.loads(proc.stdout)


def _decision(out: dict) -> str:
    return out["hookSpecificOutput"]["permissionDecision"]


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class TestHookDecisions:
    def test_native_mutator_denied(self, tmp_path: Path) -> None:
        out = _run_hook(
            {"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}},
            {"JARVIS_WORKSPACE_ROOT": str(tmp_path)},
            PROJECT_ROOT,
        )
        assert _decision(out) == "deny"

    def test_read_inside_workspace_allowed(self, tmp_path: Path) -> None:
        (tmp_path / "f.txt").write_text("hi", encoding="utf-8")
        out = _run_hook(
            {"tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "f.txt")}},
            {"JARVIS_WORKSPACE_ROOT": str(tmp_path)},
            PROJECT_ROOT,
        )
        assert _decision(out) == "allow"

    def test_read_outside_workspace_denied(self, tmp_path: Path) -> None:
        out = _run_hook(
            {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}},
            {"JARVIS_WORKSPACE_ROOT": str(tmp_path)},
            PROJECT_ROOT,
        )
        assert _decision(out) == "deny"

    def test_jarvis_mcp_tool_allowed(self, tmp_path: Path) -> None:
        out = _run_hook(
            {"tool_name": "mcp__jarvis__terminal_run", "tool_input": {"command": "pytest"}},
            {"JARVIS_WORKSPACE_ROOT": str(tmp_path)},
            PROJECT_ROOT,
        )
        assert _decision(out) == "allow"


class TestFailSecure:
    def test_missing_workspace_scope_denies(self) -> None:
        out = _run_hook(
            {"tool_name": "Read", "tool_input": {"file_path": "x"}},
            {},  # no JARVIS_WORKSPACE_ROOT
            PROJECT_ROOT,
        )
        assert _decision(out) == "deny"

    def test_garbage_stdin_denies(self) -> None:
        env = {
            "PYTHONPATH": str(PROJECT_ROOT),
            "PATH": "/usr/bin:/bin",
            "JARVIS_WORKSPACE_ROOT": "/tmp",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "backend.claude_code.hook"],
            input="}{ not json",
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PROJECT_ROOT),
        )
        assert proc.returncode == 0  # never a non-zero exit (which would proceed)
        assert _decision(json.loads(proc.stdout)) == "deny"
