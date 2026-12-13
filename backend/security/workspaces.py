"""Workspace registry (Phase 2B2, Task 4).

An explicit map of friendly name -> absolute allowed-root path. This is
the single place that answers "where may JARVIS run commands?" — the
terminal tool resolves a requested workspace name to a cwd here, and the
path-containment check uses these as its allowed roots.

**Explicit registration only — no filesystem scanning.** Projects are
listed by hand below; JARVIS never auto-discovers workspaces by walking
the disk (least privilege, SECURITY.md §25). Adding a project is a
source-code edit here, deliberately — same principle as the command
allowlist and the credential blocklist: the set of places JARVIS may
act is code, not config, so it can't be widened by an env var, a config
file, or an attacker.

This scaffolds the later Claude Code tool (2D), which will operate
against a registered workspace rather than an arbitrary path.
"""

from __future__ import annotations

from pathlib import Path

from backend.security.blocklist import PROJECT_ROOT, WORKSPACE_ROOT


class UnknownWorkspaceError(Exception):
    """Raised when a requested workspace name isn't registered. The
    message lists the known names so the caller can correct it; it never
    leaks unregistered filesystem paths.
    """

    def __init__(self, name: str, known: tuple[str, ...]) -> None:
        self.name = name
        super().__init__(f"Unknown workspace {name!r}. Registered workspaces: {list(known)}.")


# name -> absolute root. Add a project by adding a line here (and only
# here). Paths are resolved so containment checks compare real path to
# real path.
PROJECT_REGISTRY: dict[str, Path] = {
    "jarvis-xl": PROJECT_ROOT,
    "workspace": WORKSPACE_ROOT,
    # Add the owner's other projects explicitly, e.g.:
    #   "my-project": Path.home() / "projects" / "my-project",
}


def resolve_workspace(name: str) -> Path:
    """Return the registered absolute root for ``name`` (resolved), or
    raise ``UnknownWorkspaceError``. Never falls back to a default or to
    the current working directory — an unregistered name is an error.
    """
    root = PROJECT_REGISTRY.get(name)
    if root is None:
        raise UnknownWorkspaceError(name, tuple(PROJECT_REGISTRY))
    return root.resolve()


def allowed_roots() -> tuple[Path, ...]:
    """All registered roots, resolved — the allowed-roots set for the
    terminal's path-containment check.
    """
    return tuple(root.resolve() for root in PROJECT_REGISTRY.values())


def registered_workspace_names() -> tuple[str, ...]:
    """The registered workspace names (no paths). Used by the Agent layer
    to tell the model which workspaces exist, without exposing the absolute
    roots. An unregistered name the model might still propose is rejected
    by ``resolve_workspace`` during the tool's ``plan()`` — this is only a
    hint, never an authorization.
    """
    return tuple(PROJECT_REGISTRY)
