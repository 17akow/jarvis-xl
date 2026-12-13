"""Scoped, per-repository git push credentials (Phase 2D, Task 1).

**The problem this solves (2B2's live finding).** 2B2 found that JARVIS
cannot push to a real remote: the sandbox points ``HOME`` at the
workspace and the credential blocklist refuses ``~/.ssh``, so an
authenticated push has no credentials to use. That is correct by design
— JARVIS must never silently push with the owner's general SSH key — but
it means real feature-branch pushes no-op.

**The resolution, WITHOUT weakening the blocklist.** A *scoped*
credential, stored the same way as API keys (OS keychain, never
plaintext, never in the sandbox's reachable filesystem, never logged),
provided ONLY to JARVIS's own approval-gated push subprocess — never to
the Claude-Code sandbox, never to the general command sandbox, never by
unblocking ``~/.ssh``/``.env``.

**Blast radius (the point of "scoped").** The owner stores a
**fine-grained GitHub PAT scoped to the single registered repository**
(or a repo-scoped deploy token). Even if the token were somehow misused,
it grants push to exactly one repo — not the owner's whole GitHub
account, and not the general SSH key that reaches every repo and host.
This is least privilege (SECURITY.md §25) applied to the credential
itself.

**How the token reaches git without ever touching disk or argv.**
  - The token is NEVER put in the remote URL (that lands in
    ``.git/config`` on disk) and NEVER in the command line (that lands in
    ``ps``/process listings).
  - git authenticates via ``GIT_ASKPASS`` pointing at a tiny helper
    script that contains **no secret** — it only echoes two env vars. The
    token is passed in the *environment of the git process only*.
  - On single-user macOS a process's environment is readable only by the
    same user (and root); the token is never written to disk and, being
    ``register_secret``'d on load, never reaches any log. Honest scope:
    this is the single-user threat model of 2B2, not a defense against a
    determined local attacker who already controls the account.
  - ``git push --force`` and pushing to ``main``/``master`` remain DENIED
    by the command policy regardless of a valid credential — the scoped
    credential does not relax the protected-branch rule.

If no scoped credential is stored for a workspace, a push simply fails to
authenticate (the honest 2B2 behavior) rather than silently falling back
to the owner's general key. Provisioning is deliberate, per-repo, and
manual (``scripts/setup/store_git_credential.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

import keyring

from backend.core.logging import register_secret

_KEYCHAIN_SERVICE = "jarvis"

# A functional-but-minimal env for the push subprocess. Parent env is NOT
# inherited (no secret leakage). HOME points at a throwaway dir so git
# never reads the owner's ~/.gitconfig credential helpers or ~/.ssh.
_SAFE_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"

_DEFAULT_PUSH_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class PushCredential:
    """A scoped push credential. ``username`` is often ``x-access-token``
    for a GitHub PAT (any non-empty value works); ``token`` is the
    fine-grained, repo-scoped PAT/deploy token — a registered secret,
    redacted from every log.
    """

    username: str
    token: str


@dataclass(frozen=True, slots=True)
class PushResult:
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool


def _credential_key(workspace: str) -> str:
    return f"gitpush_{workspace}"


def get_push_credential(workspace: str) -> PushCredential | None:
    """Return the scoped push credential stored for ``workspace``, or
    ``None`` if none is provisioned. Registers the token for log redaction
    on the way out, so it can never reach a log line however it's later
    used.
    """
    raw = keyring.get_password(_KEYCHAIN_SERVICE, _credential_key(workspace))
    if not raw:
        return None
    data = json.loads(raw)
    username = str(data.get("username", "x-access-token")) or "x-access-token"
    token = str(data.get("token", ""))
    if not token:
        return None
    register_secret(token)
    return PushCredential(username=username, token=token)


def set_push_credential(workspace: str, username: str, token: str) -> None:
    """Store a scoped push credential for ``workspace`` in the OS keychain.

    Called only by the one-time setup script. The token is registered for
    redaction immediately so even the setup path can't log it.
    """
    register_secret(token)
    payload = json.dumps({"username": username or "x-access-token", "token": token})
    keyring.set_password(_KEYCHAIN_SERVICE, _credential_key(workspace), payload)


def _askpass_script() -> str:
    """A GIT_ASKPASS helper containing NO secret. git calls it with a
    prompt like "Username for '...'" or "Password for '...'"; it answers
    from env vars that are set only on the git process.
    """
    return (
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  Username*) printf %s "$JARVIS_GIT_USERNAME" ;;\n'
        '  *) printf %s "$JARVIS_GIT_PASSWORD" ;;\n'
        "esac\n"
    )


def build_push_env(credential: PushCredential, *, home: Path, askpass: Path) -> dict[str, str]:
    """Assemble the environment for the git push subprocess.

    The token lives ONLY here, in ``JARVIS_GIT_PASSWORD`` — never in argv,
    never on disk. Exposed as a function so a test can assert exactly what
    the git process receives (and that the token is nowhere else).
    """
    return {
        "PATH": _SAFE_PATH,
        "HOME": str(home),  # throwaway: no ~/.gitconfig, no ~/.ssh
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",  # never fall back to an interactive prompt
        "GIT_ASKPASS": str(askpass),
        "JARVIS_GIT_USERNAME": credential.username,
        "JARVIS_GIT_PASSWORD": credential.token,
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
    }


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)


async def run_git_push(
    argv: tuple[str, ...] | list[str],
    *,
    cwd: Path,
    credential: PushCredential | None,
    timeout_seconds: float = _DEFAULT_PUSH_TIMEOUT_SECONDS,
) -> PushResult:
    """Run a pre-validated ``git push`` argv with a scoped credential.

    ``argv`` must already have been vetted by the command policy (feature
    branch only, no ``--force``, never ``main``/``master``). This executor
    only adds authentication; it makes NO policy decision. ``shell=False``
    always; the whole process group is killed on timeout (no orphans).

    If ``credential`` is ``None`` the push runs without injected auth — it
    will simply fail to authenticate against a remote that needs it (the
    honest 2B2 behavior), rather than reaching for the owner's global key.
    """
    with contextlib.suppress(Exception):
        cwd = cwd.resolve()

    # A throwaway HOME (outside the repo) so git ignores the owner's global
    # config/helpers, plus the askpass helper (no secret in it). Both live
    # in a private temp dir that is removed when the push finishes.
    with tempfile.TemporaryDirectory(prefix="jarvis-push-") as tmp:
        tmp_home = Path(tmp)
        askpass = tmp_home / "askpass.sh"
        askpass.write_text(_askpass_script(), encoding="utf-8")
        askpass.chmod(askpass.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)

        if credential is not None:
            env = build_push_env(credential, home=tmp_home, askpass=askpass)
        else:
            env = {
                "PATH": _SAFE_PATH,
                "HOME": str(tmp_home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "LANG": "en_US.UTF-8",
                "LC_ALL": "en_US.UTF-8",
            }

        # Disable any inherited credential helper explicitly, belt-and-braces.
        full_argv = [argv[0], "-c", "credential.helper=", *argv[1:]]

        proc = await asyncio.create_subprocess_exec(
            *full_argv,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except TimeoutError:
            _kill_tree(proc)
            await proc.wait()
            return PushResult(stdout="", stderr="", exit_code=None, timed_out=True)
        return PushResult(
            stdout=out.decode("utf-8", errors="replace"),
            stderr=err.decode("utf-8", errors="replace"),
            exit_code=proc.returncode,
            timed_out=False,
        )
