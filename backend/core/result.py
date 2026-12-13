"""The ``Result[T]`` / ``ErrorResult`` error contract.

INTERFACES.md §19 ("Error Contracts") specifies that all interface
methods return ``Result<T>`` on success and ``ErrorResult`` on failure,
with exceptions "reserved for unexpected failures". COWORK_ZONE.md §4
repeats the rule for every interface it defines: "All return
``Result<T>`` / ``ErrorResult``, never raw exceptions for expected
failures."

**Why this file did not exist until now.** Nothing in the codebase had
implemented that contract — earlier phases raised typed exceptions and
returned plain DTOs. The closest precedent is ``AgentOutcome`` /
``AgentOutcomeKind`` in ``backend/agents/base.py``, which is already a
discriminated outcome in spirit. This module generalizes that idea into
the named contract the docs specify, because the Cowork Zone's
interfaces are the first ones whose spec mandates it by name.

**Deliberately NOT retrofitted.** Existing interfaces keep raising; this
type is used by the cowork interfaces and their implementations only.
Rewriting every prior signature to return ``Result`` would be a
repo-wide refactor with no behavioural gain, and PROJECT_RULES §24 asks
for backward compatibility wherever possible. New interfaces should
prefer it.

**Which failures belong here.** ``ErrorResult`` is for *expected*
failures the caller is meant to handle: a surface already locked, a task
that cannot leave its current state, a zone that is paused. Programming
errors and genuinely unexpected infrastructure faults still raise — a
``Result`` that can encode "the database is gone" invites callers to
ignore it.

Usage::

    result = await zone.submit_task(task)
    if isinstance(result, ErrorResult):
        logger.warning("submit rejected", extra={"code": result.code})
        return
    task_id = result.value.id       # narrowed to Ok[CoworkTask]
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Generic, TypeAlias, TypeGuard, TypeVar

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Ok(Generic[T]):
    """A successful outcome carrying its value.

    Frozen because INTERFACES.md §19 treats results as values, not
    mutable carriers — the same immutability EVENT_SYSTEM.md §25
    requires of events.
    """

    value: T


@dataclass(frozen=True, slots=True)
class ErrorResult:
    """An expected failure.

    ``code`` is a stable, machine-readable identifier (e.g.
    ``"surface_busy"``, ``"invalid_transition"``) that callers and tests
    may branch on; ``message`` is human-readable and may change.
    ``details`` carries structured context.

    Per ERROR_HANDLING.md §18 and SECURITY.md, ``details`` must never
    contain secrets, credentials, or internal stack traces — these
    values reach API responses and event payloads.
    """

    code: str
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)


Result: TypeAlias = Ok[T] | ErrorResult
"""Success (``Ok[T]``) or expected failure (``ErrorResult``).

A classic ``TypeVar``-parameterized alias rather than PEP 695 ``type``
syntax: ``requires-python`` is ">=3.11" and ruff targets ``py311``.
(mypy's ``python_version = "3.12"`` exists only so it can parse numpy's
bundled stubs — see pyproject.toml.)
"""


def is_ok(result: Result[T]) -> TypeGuard[Ok[T]]:
    """Narrow ``result`` to ``Ok[T]``.

    ``isinstance(result, Ok)`` narrows just as well; this exists for
    readability at call sites that read better as a question.
    """
    return isinstance(result, Ok)


def unwrap(result: Result[T]) -> T:
    """Return the value, raising if ``result`` is an ``ErrorResult``.

    For call sites that have already established success (and for
    tests). Deliberately raises rather than returning a default: a
    silent default would defeat the point of the contract.
    """
    if isinstance(result, ErrorResult):
        raise ValueError(f"unwrap() on ErrorResult: {result.code}: {result.message}")
    return result.value
