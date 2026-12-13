"""Sandbox (Phase 2B2, Task 2/5) — tested against REAL subprocesses, not
mocks: the process-tree kill, env isolation, output caps, and timeout are
exactly the things a fake would hide.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from backend.security.sandbox import run_sandboxed


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    return tmp_path


class TestBasicExecution:
    @pytest.mark.asyncio
    async def test_runs_and_captures_stdout(self, cwd: Path) -> None:
        result = await run_sandboxed(["echo", "hello world"], cwd=cwd, timeout_seconds=5)
        assert result.stdout.strip() == "hello world"
        assert result.exit_code == 0
        assert result.timed_out is False

    @pytest.mark.asyncio
    async def test_reports_nonzero_exit_code(self, cwd: Path) -> None:
        result = await run_sandboxed(
            ["python3", "-c", "import sys; sys.exit(3)"], cwd=cwd, timeout_seconds=10
        )
        assert result.exit_code == 3
        assert result.timed_out is False


class TestEnvIsolation:
    @pytest.mark.asyncio
    async def test_parent_env_secret_does_not_reach_child(
        self, cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("JARVIS_TEST_SECRET", "leak-me-please")
        result = await run_sandboxed(
            ["python3", "-c", "import os; print(os.environ.get('JARVIS_TEST_SECRET', 'MISSING'))"],
            cwd=cwd,
            timeout_seconds=10,
        )
        assert result.stdout.strip() == "MISSING"

    @pytest.mark.asyncio
    async def test_child_env_is_minimal(self, cwd: Path) -> None:
        result = await run_sandboxed(
            ["python3", "-c", "import os; print(sorted(os.environ))"], cwd=cwd, timeout_seconds=10
        )
        # Only the explicit allowlist keys (plus whatever the OS injects for
        # a process, which python doesn't add to os.environ) should show.
        assert "JARVIS_TEST_SECRET" not in result.stdout
        assert "PATH" in result.stdout
        assert "HOME" in result.stdout


class TestOutputCaps:
    @pytest.mark.asyncio
    async def test_output_is_capped_not_ballooned(self, cwd: Path) -> None:
        result = await run_sandboxed(
            ["python3", "-c", "print('x' * 100000)"],
            cwd=cwd,
            timeout_seconds=10,
            max_output_bytes=1000,
        )
        assert len(result.stdout) <= 1000
        assert result.output_truncated is True


class TestTimeoutKillsProcessTree:
    @pytest.mark.asyncio
    async def test_timeout_kills_the_command(self, cwd: Path) -> None:
        started = time.monotonic()
        result = await run_sandboxed(["sleep", "60"], cwd=cwd, timeout_seconds=1.0)
        assert result.timed_out is True
        assert time.monotonic() - started < 5  # killed promptly, not after 60s

    @pytest.mark.asyncio
    async def test_timeout_kills_child_processes_no_orphans(self, cwd: Path) -> None:
        """The real orphan test: a command that spawns a child which would
        outlive it. After the wall-clock kill, the CHILD must be dead too
        (killpg on the process group), or we've leaked an orphan.
        """
        # Parent writes the child's PID to a file, then both sleep long.
        code = (
            "import subprocess, os, time;"
            " p = subprocess.Popen(['sleep', '120']);"
            " open('child.pid', 'w').write(str(p.pid));"
            " time.sleep(120)"
        )
        result = await run_sandboxed(["python3", "-c", code], cwd=cwd, timeout_seconds=1.5)
        assert result.timed_out is True

        child_pid = int((cwd / "child.pid").read_text().strip())
        # Poll briefly for the SIGKILL to land on the whole group.
        for _ in range(40):
            try:
                os.kill(child_pid, 0)  # 0 = existence check
            except ProcessLookupError:
                break  # child is gone — no orphan
            time.sleep(0.05)
        else:
            pytest.fail(f"orphaned child process {child_pid} survived the timeout kill")
