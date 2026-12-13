"""Command policy (Phase 2B2, Task 1) — the terminal's version of the
filesystem blocklist, but ALLOWLIST-shaped.

**Why an allowlist, not a blocklist (the core decision of this phase).**
A blocklist of "dangerous commands" is unwinnable: block ``rm`` and the
model reaches for ``python -c "os.remove(...)"``; block ``curl`` and it
uses ``wget``; and shell metacharacters let one allowed command smuggle a
forbidden one. Enumerating all badness is the losing side of a decades-old
problem. An allowlist inverts it — only explicitly-permitted programs run,
everything else is refused by default (SECURITY.md §2 "Secure by Default",
§25 "least privilege"). This is a deliberate DEVIATION from SECURITY.md
§12, which frames terminal safety as a blocklist ("rm -rf /, sudo, ..."):
we go the other way. Flagged in the report.

**Widening needs a source change.** The allowlist and the per-command
rules are module-level Python. There is no env var, no config file, no
runtime setter — the same property proven in 2B (the app reads zero
environment variables). Adding a program is an edit here.

The allowlist narrows WHAT runs; it is NOT sufficient alone — an allowed
program can still do damage (``git push``, ``python`` runs anything).
The sandbox (``backend/security/sandbox.py``) and the per-operation risk
tiers narrow HOW MUCH damage. All three layers, not one.

This module is PURE: it validates the command string, classifies the
risk tier, and identifies which arguments are filesystem paths — but it
performs NO I/O. The terminal tool runs the identified ``path_args``
through the 2B credential blocklist + workspace containment (that's the
I/O part), so a ``cat ~/.ssh/id_rsa`` is refused even though ``cat`` is
allowed.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass

from backend.core.interfaces import RiskTier
from backend.core.tool_exceptions import ToolValidationError

# Shell-control constructs. With shell=False these are inert (never
# interpreted), but we reject them explicitly so the refusal is visible,
# not silently-passed-as-a-literal. ``$(`` catches command substitution
# while leaving ordinary parens in quoted code (e.g. python) alone; bare
# ``$`` is allowed for the same reason. ``~`` is deliberately NOT here —
# it must reach the path resolver so ``cat ~/.ssh/...`` is caught by the
# credential blocklist rather than dismissed as a metacharacter.
_METACHARACTERS: tuple[str, ...] = (";", "|", "&", "$(", "`", "<", ">", "\n")

# The allowlist. Widen only by editing this set (and adding rules below).
# Grouped by how they're handled; the report lists the rationale per group.
_READ_ONLY = frozenset({"ls", "cat", "head", "tail", "wc", "pwd", "echo"})
_BENIGN_WAIT = frozenset({"sleep"})
_CODE_RUNTIMES = frozenset({"python", "python3", "node", "pytest"})
_PACKAGE_MANAGERS = frozenset({"pip", "pip3", "npm", "pnpm", "yarn"})
_ALLOWED_PROGRAMS = _READ_ONLY | _BENIGN_WAIT | _CODE_RUNTIMES | _PACKAGE_MANAGERS | {"git"}

# git sub-commands we permit, with their tiers. Anything else (reset,
# clean, checkout, rebase, ...) is denied this phase — widen deliberately.
_GIT_READONLY = frozenset({"status", "diff", "log", "show", "branch"})
_GIT_REVERSIBLE = frozenset({"add", "commit"})
_PROTECTED_BRANCHES = frozenset({"main", "master"})
_FORCE_FLAGS = frozenset({"--force", "-f", "--force-with-lease"})
_ALLOWED_PUSH_FLAGS = frozenset({"-u", "--set-upstream"})

# Programs whose non-flag positional arguments are filesystem paths (to be
# run through the credential blocklist + containment by the caller).
_PATH_POSITIONAL_PROGRAMS = _READ_ONLY - {"echo", "pwd"}


@dataclass(frozen=True, slots=True)
class CommandValidation:
    """Result of validating a command string. If ``blocked_reason`` is
    set the command is a hard DENY (un-approvable); otherwise ``tier``
    drives the Policy Engine and ``path_args`` are the arguments the
    caller must vet against the filesystem blocklist.
    """

    argv: tuple[str, ...]
    tier: RiskTier
    path_args: tuple[str, ...]
    blocked_reason: str | None


def _blocked(argv: tuple[str, ...], reason: str) -> CommandValidation:
    # Conservative tier on a denied command — it never runs, so the tier is
    # informational; L2 keeps it out of any "auto-allow" reading.
    return CommandValidation(
        argv=argv, tier=RiskTier.L2_DESTRUCTIVE, path_args=(), blocked_reason=reason
    )


def validate_command(command: str) -> CommandValidation:
    """Validate a raw command string against the allowlist and per-command
    rules. Raises ``ToolValidationError`` only for structurally unusable
    input (empty / unparseable quoting); policy refusals return a
    ``CommandValidation`` with ``blocked_reason`` set (so they're audited
    as blocked, never as a shape error).
    """
    for meta in _METACHARACTERS:
        if meta in command:
            return _blocked(
                (),
                f"shell metacharacter {meta!r} is not allowed "
                "(commands never run through a shell)",
            )

    try:
        argv = tuple(shlex.split(command))
    except ValueError as exc:
        raise ToolValidationError(f"could not parse command: {exc}") from exc
    if not argv:
        raise ToolValidationError("empty command")

    program = argv[0]
    if "/" in program:
        return _blocked(argv, "program must be a bare name, not a path to an executable")
    if program not in _ALLOWED_PROGRAMS:
        return _blocked(argv, f"program {program!r} is not on the allowlist")

    args = argv[1:]
    if program == "git":
        return _validate_git(argv, args)
    if program in _READ_ONLY:
        return _validate_readonly(argv, program, args)
    if program in _BENIGN_WAIT:
        return CommandValidation(argv, RiskTier.L1_REVERSIBLE, (), None)
    if program in _CODE_RUNTIMES:
        return CommandValidation(argv, RiskTier.L2_DESTRUCTIVE, _script_path_args(args), None)
    # package managers
    return CommandValidation(argv, RiskTier.L2_DESTRUCTIVE, (), None)


def _validate_readonly(
    argv: tuple[str, ...], program: str, args: tuple[str, ...]
) -> CommandValidation:
    path_args = _positional(args) if program in _PATH_POSITIONAL_PROGRAMS else ()
    return CommandValidation(argv, RiskTier.L0_READ_ONLY, path_args, None)


def _script_path_args(args: tuple[str, ...]) -> tuple[str, ...]:
    """For a code runtime, the script file (if any) is a path to vet.
    ``-c <code>`` / ``-m <module>`` carry code/module names, not paths, so
    they contribute none — the honest limit (an interpreter can open any
    path internally) is documented on the terminal tool / report.
    """
    if "-c" in args or "-m" in args:
        return ()
    return _positional(args)[:1]


def _validate_git(argv: tuple[str, ...], args: tuple[str, ...]) -> CommandValidation:
    if not args:
        return _blocked(argv, "git requires a sub-command")
    sub = args[0]
    rest = args[1:]

    if sub in _GIT_READONLY:
        return CommandValidation(argv, RiskTier.L0_READ_ONLY, (), None)
    if sub == "add":
        return CommandValidation(argv, RiskTier.L1_REVERSIBLE, _positional(rest), None)
    if sub == "commit":
        # commit args are flags/messages, not paths.
        return CommandValidation(argv, RiskTier.L1_REVERSIBLE, (), None)
    if sub == "push":
        return _validate_git_push(argv, rest)
    return _blocked(argv, f"git sub-command {sub!r} is not allowed")


def _validate_git_push(argv: tuple[str, ...], rest: tuple[str, ...]) -> CommandValidation:
    flags = [a for a in rest if a.startswith("-")]
    positionals = [a for a in rest if not a.startswith("-")]

    for flag in flags:
        if flag in _FORCE_FLAGS:
            return _blocked(argv, "git push --force is never allowed")
        if flag not in _ALLOWED_PUSH_FLAGS:
            return _blocked(argv, f"git push flag {flag!r} is not allowed")

    # Require an explicit remote + branch so the target is unambiguous —
    # a bare ``git push`` pushes the current branch, which we can't inspect
    # without running git, so we refuse it rather than risk pushing to main.
    if len(positionals) != 2:
        return _blocked(
            argv,
            "git push must name the remote and branch explicitly "
            "(e.g. 'git push origin my-feature')",
        )
    _remote, branch = positionals
    # A ``src:dst`` refspec pushes to ``dst``; the plain form pushes to a
    # same-named branch. Either way the DESTINATION is what matters.
    destination = branch.split(":", 1)[1] if ":" in branch else branch
    if destination in _PROTECTED_BRANCHES:
        return _blocked(
            argv,
            f"pushing to protected branch {destination!r} is never allowed, " "even with approval",
        )
    return CommandValidation(argv, RiskTier.L2_DESTRUCTIVE, (), None)


def _positional(args: tuple[str, ...]) -> tuple[str, ...]:
    """Non-flag arguments (those not starting with ``-``)."""
    return tuple(a for a in args if not a.startswith("-"))
