"""Driving Claude Code headless (Phase 2D, Task 5).

Assembles the ``claude -p`` invocation under Model B-mcp/hybrid and turns
its stream into a structured summary. Split from the tool so the tool can
be tested with a fake runner, and so the fragile bits (argv/settings/mcp
assembly, stream parsing) are isolated and unit-testable.

The governance wiring, in one place:
  - ``--settings`` injects the PreToolUse gate hook (matcher ``*``) — the
    backstop that path-gates native reads and denies anything unexpected.
  - ``--disallowed-tools`` removes the native mutating/exec tools (Bash,
    Edit, Write, …) so Claude Code must use the JARVIS MCP tools.
  - ``--mcp-config`` adds the ``jarvis`` governed MCP server (terminal +
    workspace-jailed writes, through the ToolManager).
  - ``--permission-mode default`` (never ``bypassPermissions``, never
    ``--dangerously-skip-permissions``, never ``--bare``/``--safe-mode``
    which would DISABLE hooks).
  - cwd + env pin the single workspace, the grant file, and the audit log.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

_JARVIS_MCP_PREFIX = "mcp__jarvis__"
_NATIVE_MUTATORS_TO_REMOVE = (
    "Bash",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    "Task",
)


@dataclass(frozen=True, slots=True)
class ClaudeRunConfig:
    workspace_name: str
    workspace_root: Path
    task: str
    grant_file: Path
    audit_path: Path
    timeout_seconds: float


@dataclass(slots=True)
class ClaudeRunResult:
    """A structured summary of a run — NOT raw unbounded output (the tool
    returns this; the Tool Manager redacts it)."""

    commands_run: list[str] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)
    summary: str = ""
    action_count: int = 0
    exit_code: int | None = None
    timed_out: bool = False


def parse_stream_events(lines: list[str]) -> ClaudeRunResult:
    """Pure parser for ``--output-format stream-json`` output. Extracts the
    governed actions Claude Code took (its JARVIS MCP tool calls) and the
    final result text. Unknown/other line shapes are ignored.
    """
    result = ClaudeRunResult()
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            continue
        msg_type = msg.get("type")
        if msg_type == "assistant":
            for block in msg.get("message", {}).get("content", []):
                if block.get("type") != "tool_use":
                    continue
                name = str(block.get("name", ""))
                if not name.startswith(_JARVIS_MCP_PREFIX):
                    continue
                result.action_count += 1
                bare = name[len(_JARVIS_MCP_PREFIX) :]
                inp = block.get("input", {}) or {}
                if bare == "terminal_run":
                    result.commands_run.append(str(inp.get("command", "")))
                elif bare in ("fs_write", "fs_mkdir"):
                    result.files_changed.append(str(inp.get("path", "")))
        elif msg_type == "result":
            result.summary = str(msg.get("result", ""))
    return result


class ClaudeCodeRunner(ABC):
    """Runs one Claude Code session and returns a structured summary."""

    @abstractmethod
    async def run(self, config: ClaudeRunConfig) -> ClaudeRunResult:
        raise NotImplementedError


class RealClaudeCodeRunner(ClaudeCodeRunner):
    """Launches the real ``claude`` CLI headless under full governance."""

    def __init__(
        self,
        *,
        claude_path: str = "claude",
        python_executable: str | None = None,
        project_root: Path | None = None,
    ) -> None:
        self._claude = claude_path
        self._python = python_executable or sys.executable
        self._project_root = project_root or Path(__file__).resolve().parents[2]

    def _settings_json(self) -> str:
        hook_cmd = f"{self._python} -m backend.claude_code.hook"
        return json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "*", "hooks": [{"type": "command", "command": hook_cmd}]}
                    ]
                }
            }
        )

    def _mcp_config_json(self, config: ClaudeRunConfig, env: dict[str, str]) -> str:
        return json.dumps(
            {
                "mcpServers": {
                    "jarvis": {
                        "command": self._python,
                        "args": ["-m", "backend.claude_code.mcp_server"],
                        "env": env,
                    }
                }
            }
        )

    def _child_env(self, config: ClaudeRunConfig) -> dict[str, str]:
        # A functional env for `claude` (it needs its own config/auth), plus
        # the JARVIS_* scope the hook and MCP server read. NOT the JARVIS
        # backend's secrets — this is claude's own process.
        base = dict(os.environ)
        base.update(
            {
                "PYTHONPATH": str(self._project_root),
                "JARVIS_WORKSPACE_NAME": config.workspace_name,
                "JARVIS_WORKSPACE_ROOT": str(config.workspace_root),
                "JARVIS_GRANT_FILE": str(config.grant_file),
                "JARVIS_AUDIT_LOG": str(config.audit_path),
            }
        )
        return base

    async def run(self, config: ClaudeRunConfig) -> ClaudeRunResult:
        env = self._child_env(config)
        jarvis_env = {
            "PYTHONPATH": str(self._project_root),
            "JARVIS_WORKSPACE_NAME": config.workspace_name,
            "JARVIS_WORKSPACE_ROOT": str(config.workspace_root),
            "JARVIS_GRANT_FILE": str(config.grant_file),
            "JARVIS_AUDIT_LOG": str(config.audit_path),
        }
        argv = [
            self._claude,
            "-p",
            config.task,
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "default",
            "--settings",
            self._settings_json(),
            "--mcp-config",
            self._mcp_config_json(config, jarvis_env),
            "--disallowed-tools",
            *_NATIVE_MUTATORS_TO_REMOVE,
        ]

        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(config.workspace_root),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, _err = await asyncio.wait_for(proc.communicate(), timeout=config.timeout_seconds)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            await proc.wait()
            result = ClaudeRunResult(timed_out=True)
            result.summary = "Claude Code run exceeded its time limit and was stopped."
            return result

        lines = out.decode("utf-8", errors="replace").splitlines()
        result = parse_stream_events(lines)
        result.exit_code = proc.returncode
        return result
