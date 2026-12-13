"""Vault registry — an explicit map of friendly name -> Obsidian vault root.

**Why this is NOT ``workspaces.py``.** Vaults used to resolve through
``PROJECT_REGISTRY``, which is also what ``allowed_roots()`` hands the
terminal tool as its path-containment set. Registering the owner's Obsidian
vault there would therefore have done something nobody asked for: granted
JARVIS the right to run shell commands inside the notes. A vault is a place
to read and write markdown; it is not a place to execute anything. Two
different authorities want two different registries, and merging them means
the weaker one silently inherits the stronger one's reach.

So the split is the point of the file:

    workspaces.py   "where may JARVIS run commands"    -> terminal, Claude Code
    vaults.py       "where may JARVIS read/write notes" -> Knowledge Manager

Nothing here is ever passed to ``allowed_roots()``.

**Explicit registration only — no filesystem scanning**, exactly as
``workspaces.py`` argues at greater length: JARVIS never auto-discovers a
vault by walking the disk, and never by reading Obsidian's own
``obsidian.json``. Adding a vault is a source-code edit here, deliberately —
the set of places JARVIS may act is code, not config, so it cannot be
widened by an env var, a config file, or an attacker who can write one.
"""

from __future__ import annotations

from pathlib import Path


class UnknownVaultError(Exception):
    """Raised when a requested vault name isn't registered. The message
    lists the known names so the caller can correct it; it never leaks
    unregistered filesystem paths.
    """

    def __init__(self, name: str, known: tuple[str, ...]) -> None:
        self.name = name
        super().__init__(f"Unknown vault {name!r}. Registered vaults: {list(known)}.")


#: name -> absolute vault root. Add a vault by adding a line here (and only
#: here). Paths are resolved so containment checks compare real path to real
#: path — which also means a vault reached through a symlink is registered as
#: its real location, not the link.
VAULT_REGISTRY: dict[str, Path] = {
    # The owner's Obsidian vault, as reported by Obsidian itself. Registered
    # by its real path rather than read from Obsidian's config at runtime:
    # obsidian.json is an ordinary user-writable file, and letting it decide
    # where JARVIS may write would move this boundary out of code.
    "obsidian": Path.home() / "Documents" / "Obsidian Vault",
}


#: Folders inside a vault that JARVIS must not index, read into context, or
#: write to. Matched against EVERY path segment, case-insensitively.
#:
#: **Every segment, not just the first — and that distinction was a live
#: leak.** The first version matched only the top level, so `Private/` was
#: protected and `Anything/Private/` was not. The owner then dropped a
#: second vault structure into the vault, containing its own
#: `JARVIS_Brain_v2/Private/Identity/` with a passport number, home
#: address, phone and student ID. The next sweep indexed all of it. Nothing
#: warned, because from the indexer's point of view it was an ordinary
#: folder one level down.
#:
#: A folder called Private is private wherever it sits. Anything narrower
#: is a rule the owner has to remember, and a rule you have to remember is
#: not a boundary.
#:
#: **Why an exclusion exists at all.** Everything indexed is reachable by
#: automatic context retrieval, which means it can be pulled into a prompt
#: by a loose semantic match and end up in a spoken reply. That is the
#: right default for notes and exactly the wrong one for a passport number.
#: The owner needs somewhere inside their own vault that JARVIS can see is
#: there and will not read.
#:
#: **Why not just use a dot-folder.** The indexer already skips
#: dot-prefixed segments, so ``.private/`` would work — and would be
#: useless, because Obsidian hides dot-folders too. The owner could not
#: open their own file. An explicit name keeps the note ordinary in
#: Obsidian and invisible to JARVIS, which is the actual requirement.
#:
#: **What this is NOT.** It is not encryption and not access control. The
#: file sits in plain text on disk, readable by anything else on the
#: machine, and by JARVIS itself through the filesystem tool if the owner
#: asks for it by path. It removes the content from AUTOMATIC retrieval —
#: the accidental route — and nothing more. Anyone needing real secrecy
#: needs a different mechanism, and should not be told this one is it.
EXCLUDED_FOLDERS: frozenset[str] = frozenset({"private"})


def is_excluded(relative_path: str) -> bool:
    """True when ANY folder on the path is an excluded one.

    Checks every segment rather than the first: a `Private` folder nested
    inside another structure is exactly as private as one at the top, and
    the version that only looked at the top level let a real passport
    number into the index.

    The file's own name is excluded from the check — a note called
    `private.md` is a note, not a folder, and treating it as a boundary
    would silently drop a document the owner expected to be searchable.
    """
    parts = [p for p in relative_path.replace("\\", "/").strip("/").split("/") if p]
    return any(part.lower() in EXCLUDED_FOLDERS for part in parts[:-1])


def resolve_vault(name: str) -> Path:
    """Return the registered absolute root for ``name`` (resolved), or raise
    ``UnknownVaultError``. Never falls back to a default or to the current
    working directory — an unregistered name is an error.
    """
    root = VAULT_REGISTRY.get(name)
    if root is None:
        raise UnknownVaultError(name, tuple(VAULT_REGISTRY))
    return root.resolve()


def registered_vault_names() -> tuple[str, ...]:
    """The registered vault names (no paths). Used to tell the model which
    vaults exist without exposing absolute roots — a hint, never an
    authorization: a name the model invents is still rejected by
    ``resolve_vault``.
    """
    return tuple(VAULT_REGISTRY)
