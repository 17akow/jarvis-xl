"""Normalized tool errors.

The Tool Manager (``backend/managers/tool_manager.py``) catches these and
turns them into the TOOLS.md §23 error envelope. Callers never see a raw
Python exception or stack trace (SECURITY.md §19, TOOLS.md §22 "Errors
never crash the application"). The categories mirror TOOLS.md §22's
"Failure Categories" list.

Kept separate from ``backend/core/exceptions.py`` (Service Registry / DI
errors) and ``backend/core/llm_exceptions.py`` (provider errors), each of
which has its own docstring scope — same one-module-per-concern precedent.
"""

from __future__ import annotations


class ToolError(Exception):
    """Base class for all normalized tool errors."""

    #: Stable, machine-readable code emitted in the §23 error envelope's
    #: ``error.type`` field. Overridden per subclass.
    error_type = "InternalError"


class ToolValidationError(ToolError):
    """The tool's arguments were malformed / failed schema validation
    (TOOLS.md §22 "Validation Error", SECURITY.md §18). Raised in
    ``plan()`` before any side effect.
    """

    error_type = "ValidationError"


class ToolPermissionError(ToolError):
    """The Policy Engine denied the operation — either it is blocklisted
    (can never be approved) or approval was required and not granted
    (TOOLS.md §22 "Permission Error"). The message is safe to show the
    user and never leaks a secret or a raw path outside the workspace.
    """

    error_type = "PermissionError"


class ToolExecutionError(ToolError):
    """The operation was allowed and attempted but failed at runtime —
    e.g. the file did not exist, a permission-denied at the OS level
    (TOOLS.md §22 "Execution Error").
    """

    error_type = "ExecutionError"


class ToolTimeoutError(ToolError):
    """The operation exceeded its time budget (TOOLS.md §22 "Timeout")."""

    error_type = "Timeout"
