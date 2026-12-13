"""The hard filesystem boundary (Phase 2B, Task 2).

This is the single point that answers "is JARVIS allowed to touch this
path at all?" It enforces two things, both on the RESOLVED real path
(symlinks followed, ``..`` collapsed) so a crafted string cannot slip
past a naive prefix check:

  1. Workspace containment — the path must resolve inside an explicitly
     allowed root (SECURITY.md §11 "Project directory / Approved
     workspaces"). Anything else — system dirs, home, ``/`` — is denied.
  2. A hard credential blocklist — ``.env`` files, ``~/.ssh``, and known
     secret/credential files are denied EVEN INSIDE an allowed root
     (defense in depth, SECURITY.md §2/§9/§11).

**Why this is code, not config (the whole point of this phase).** The
credential patterns and the check logic are module-level Python
constants and functions. There is deliberately NO env var, NO config
file, NO runtime setting, and NO public setter that can remove an entry
or disable a check. Weakening this boundary requires editing this source
file and re-running the test suite — which is exactly what the project
owner asked for: "put the boundary in hard now, loosen it later ON
PURPOSE if needed. A blocklist that can be disabled by configuration can
be disabled by an attacker or by accident."

The one thing that IS injectable — ``PathValidator(allowed_roots=...)``
— is the *allowed-roots list*, and only via a typed constructor
argument (never env/config/runtime). Production wiring
(``backend/bootstrap.py``) passes nothing, so the running app always
uses ``DEFAULT_ALLOWED_ROOTS`` below. Tests point a validator at a temp
dir. This is not a bypass: anyone who can construct their own validator
pointed at ``/`` already has Python execution on the box, at which point
no in-process check is a meaningful barrier anyway. The credential
blocklist is NOT injectable and applies no matter what roots are set.
"""

from __future__ import annotations

from pathlib import Path

# The project repository root: this file is backend/security/blocklist.py,
# so parents[2] is Jarvis-XL/.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# A dedicated scratch workspace for tool writes/deletes. Under the project
# root and gitignored. Kept as a *named, separate* root (not just "the
# project dir") so the intent is explicit: this is where JARVIS may
# freely create things.
WORKSPACE_ROOT = PROJECT_ROOT / "workspace"

# The ONLY paths JARVIS may touch, by default. NOT the home directory,
# NOT "/". Reads of the repo (docs, etc.) are useful and low-risk (L0);
# the scratch workspace is where writes/deletes happen.
DEFAULT_ALLOWED_ROOTS: tuple[Path, ...] = (PROJECT_ROOT, WORKSPACE_ROOT)


class PathNotAllowedError(Exception):
    """Raised when a resolved path fails the workspace or credential
    check. ``reason`` and ``resolved_path`` are both safe to log (the
    resolved path is a filesystem location, not a secret's contents) —
    see ``backend/security/audit.py``, which records exactly these.
    """

    def __init__(self, reason: str, resolved_path: Path) -> None:
        self.reason = reason
        self.resolved_path = resolved_path
        super().__init__(reason)


def _credential_block_reason(resolved: Path) -> str | None:
    """Return a human-readable reason if ``resolved`` is a known
    credential/secret location, else ``None``. Matched on the resolved
    real path so a symlink named innocently but pointing at ``~/.ssh``
    is still caught.

    The set below is the common macOS/Linux credential surface; it is
    intentionally broad (deny-more, not less). Documented choices:
    ``.env*`` (app secrets), ``.ssh`` (SSH keys), ``.aws/credentials``,
    ``.config/gcloud`` (GCP), ``.netrc``, ``.git-credentials``, private
    key files (``id_rsa``/``.pem``/``.key`` and friends), and macOS
    keychains.
    """
    parts = set(resolved.parts)
    name = resolved.name

    if ".ssh" in parts:
        return "SSH key directory (~/.ssh) is never accessible"
    if name == ".env" or name.startswith(".env."):
        return "environment/secrets file (.env*) is never accessible"
    if name == ".netrc":
        return ".netrc credentials file is never accessible"
    if name == ".git-credentials":
        return "git credentials file is never accessible"
    if ".aws" in parts and name == "credentials":
        return "AWS credentials file is never accessible"
    if ".config" in parts and "gcloud" in parts:
        return "gcloud credentials directory is never accessible"
    if "Keychains" in parts or name.endswith((".keychain", ".keychain-db")):
        return "macOS keychain is never accessible"
    if name in {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}:
        return "SSH private key is never accessible"
    if name.endswith((".pem", ".key")):
        return "private key file is never accessible"
    return None


class PathValidator:
    """Resolves and vets a raw path argument against the boundary above.

    Not thread-affine, holds no mutable state — one instance is
    constructed in ``backend/bootstrap.py`` and shared. Relative paths
    resolve against ``base_dir`` (the first allowed root by default), so
    behavior does not depend on the process's current working directory.
    """

    def __init__(
        self,
        allowed_roots: tuple[Path, ...] | None = None,
        *,
        base_dir: Path | None = None,
    ) -> None:
        roots = allowed_roots if allowed_roots is not None else DEFAULT_ALLOWED_ROOTS
        # Resolve roots once so containment checks compare real path to
        # real path (a root itself could be reached via a symlink).
        self._allowed_roots = tuple(root.resolve() for root in roots)
        self._base_dir = (base_dir or self._allowed_roots[0]).resolve()

    def resolve_and_check(self, raw_path: str) -> Path:
        """Resolve ``raw_path`` to a real absolute path and enforce the
        boundary. Returns the resolved ``Path`` if allowed; raises
        ``PathNotAllowedError`` (never returns a forbidden path).

        Order is fail-closed: credential blocklist FIRST (so a blocked
        credential file is reported as such even if it somehow sat inside
        a root), then workspace containment.
        """
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = self._base_dir / candidate
        # strict=False: a not-yet-existing target (e.g. a file about to be
        # created) still gets its parent symlinks/.. resolved and
        # normalized, which is what the containment check needs.
        resolved = candidate.resolve()

        reason = _credential_block_reason(resolved)
        if reason is not None:
            raise PathNotAllowedError(reason, resolved)

        if not any(self._is_within(resolved, root) for root in self._allowed_roots):
            raise PathNotAllowedError("path is outside the allowed workspace roots", resolved)

        return resolved

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        return path == root or root in path.parents
