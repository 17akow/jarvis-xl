"""The command sandbox (Phase 2B2, Task 2).

SECURITY.md §24 lists "Runtime sandboxing" as a future enhancement —
this is the first, honestly-scoped instalment of it.

**Threat model, scoped honestly.** Target: the project owner's own
single-user macOS machine. This defends against *mistakes, runaway
processes, and prompt-injection-shaped commands* — NOT against a
determined local attacker who already controls the user account. An
in-process sandbox without a container or VM cannot beat someone who can
already run their own code; claiming otherwise would be dishonest.

**Real guarantees (what this DOES):**
  - ``shell=False`` with a list argv — the command never reaches ``/bin/sh``
    as a string, so shell metacharacters are not interpreted (this is the
    actual protection; the command-policy metacharacter check is
    defense-in-depth on top).
  - Controlled working directory — the process starts in a chosen,
    resolved workspace root, never an inherited/arbitrary cwd. Combined
    with the command policy resolving path arguments up front, this closes
    the exec-time TOCTOU 2B flagged: there is no "resolve a path, then
    re-open it via a swapped symlink" gap, because the program is exec'd
    directly on a fixed cwd and the vetted argv — a swapped symlink can't
    redirect *which program runs* or *where it starts*.
  - Minimal environment — the child gets ONLY an explicit allowlist of env
    vars (a scoped PATH, HOME pointed at the workspace, locale). The
    parent process's environment is NOT inherited, so a secret sitting in
    the parent env can't leak to the child. (2B already proved the app
    reads no env vars, so the parent env should hold no app secrets anyway
    — this is belt-and-suspenders.)
  - Wall-clock timeout that kills the whole process GROUP (SIGKILL via
    ``killpg``), so a command that spawns children doesn't leave orphans.
  - CPU-time rlimit, best-effort memory rlimit (see limits below).
  - Output caps — captured stdout/stderr are bounded, so a command that
    prints forever can't exhaust memory (it's truncated; infinite output
    is ultimately stopped by the wall-clock timeout).

**Real limits (what this does NOT do — stated so nobody overclaims):**
  - NO filesystem jail. Once an allowed interpreter (``python``, ``node``)
    runs, it can read/write any path the user can — the controlled cwd
    does not confine its internal file access. This is why code runtimes
    are L2 (approval) and why the credential blocklist only constrains a
    command's explicit path ARGUMENTS, not what an interpreter opens
    internally. A real filesystem jail needs a container/VM (future).
  - NO network egress control. True per-process egress blocking on macOS
    needs a packet filter / network extension we don't set up here. So
    network-capable commands (``git push``, ``npm install``) are treated
    as higher-risk (L2, approval) rather than claimed to be
    network-contained. We do not fake an egress guarantee.
  - Memory rlimit (``RLIMIT_AS``) is unreliable on macOS and may be
    ignored by the kernel; the wall-clock timeout and output cap are the
    dependable resource controls. CPU rlimit is honored.
  - A child that calls ``setsid`` itself escapes the killed group. Out of
    scope for the mistakes/runaway threat model.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import resource
import signal
from dataclasses import dataclass
from pathlib import Path

# Only these env vars reach the child. No parent-env inheritance.
_SAFE_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"

_DEFAULT_TIMEOUT_SECONDS = 15.0
_DEFAULT_CPU_SECONDS = 10
_DEFAULT_MEMORY_BYTES = 1024 * 1024 * 1024  # 1 GiB (best-effort on macOS)
_DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024  # 1 MiB per stream


@dataclass(frozen=True, slots=True)
class SandboxResult:
    stdout: str
    stderr: str
    exit_code: int | None
    """None when the process was killed (timeout) rather than exiting."""
    timed_out: bool
    output_truncated: bool


def _minimal_env(cwd: Path) -> dict[str, str]:
    return {
        "PATH": _SAFE_PATH,
        "HOME": str(cwd),  # point HOME at the workspace, not the real home
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TMPDIR": str(cwd),
    }


def _apply_rlimits(cpu_seconds: int, memory_bytes: int) -> None:  # pragma: no cover - child process
    """Runs in the forked child before exec. Sets CPU (reliable) and
    address-space (best-effort; macOS may ignore) limits. Errors are
    swallowed — a limit we can't set must not prevent the command running,
    the wall-clock timeout is the backstop.
    """
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))


async def _read_capped(stream: asyncio.StreamReader | None, cap: int) -> tuple[str, bool]:
    """Drain ``stream`` fully (so the child never blocks on a full pipe →
    no deadlock), but KEEP at most ``cap`` bytes. Returns the kept text and
    whether more than ``cap`` bytes were seen (truncated).
    """
    if stream is None:  # pragma: no cover - stdout/stderr are always piped here
        return "", False
    kept = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if len(kept) < cap:
            kept += chunk[: cap - len(kept)]
        if len(kept) >= cap:
            truncated = True
    return kept.decode("utf-8", errors="replace"), truncated


async def _drain(proc: asyncio.subprocess.Process, cap: int) -> tuple[str, bool, str, bool]:
    (out, out_trunc), (err, err_trunc) = await asyncio.gather(
        _read_capped(proc.stdout, cap), _read_capped(proc.stderr, cap)
    )
    await proc.wait()
    return out, out_trunc, err, err_trunc


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the child's whole process group (it's a session leader via
    ``start_new_session``), so spawned children die too — no orphans.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)


async def run_sandboxed(
    argv: tuple[str, ...] | list[str],
    *,
    cwd: Path,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    cpu_seconds: int = _DEFAULT_CPU_SECONDS,
    memory_bytes: int = _DEFAULT_MEMORY_BYTES,
    max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
) -> SandboxResult:
    """Run ``argv`` (never a shell string) inside the sandbox. See the
    module docstring for exactly what is and isn't guaranteed.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=_minimal_env(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,  # own process group, so _kill_tree gets the children
        preexec_fn=lambda: _apply_rlimits(cpu_seconds, memory_bytes),
    )

    try:
        out, out_trunc, err, err_trunc = await asyncio.wait_for(
            _drain(proc, max_output_bytes), timeout=timeout_seconds
        )
    except TimeoutError:
        _kill_tree(proc)
        await proc.wait()
        return SandboxResult(
            stdout="", stderr="", exit_code=None, timed_out=True, output_truncated=False
        )

    return SandboxResult(
        stdout=out,
        stderr=err,
        exit_code=proc.returncode,
        timed_out=False,
        output_truncated=out_trunc or err_trunc,
    )
