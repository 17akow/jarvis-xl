"""The two lowest-risk tools: filesystem read and filesystem write
(Phase 2B, Task 6). Deliberately the safest tools that still exercise
every Policy Engine path — L0 auto-allow (read/list), L1 auto-allow
(create), L2 approval (delete/overwrite), and hard-blocklist DENY
(credential files, outside-workspace, traversal). No terminal, no
network, no exec — those are later phases.

Both tools run every path argument through
``backend.security.blocklist.PathValidator`` during ``plan()`` — the
untrusted argument (SECURITY.md §18) is resolved to a real path and
vetted BEFORE any filesystem side effect. A blocked path becomes
``ToolPlan.blocked_reason``, which the Policy Engine turns into an
un-approvable DENY (see ``backend/security/policy.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from backend.core.interfaces import ITool, RiskTier, ToolPlan
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.security.blocklist import PathNotAllowedError, PathValidator

# A single read is capped so a pathological target (huge/binary file)
# can't exhaust memory. Reads over this fail cleanly rather than OOM.
_MAX_READ_BYTES = 1_048_576  # 1 MiB


def _require_str_arg(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or value == "":
        raise ToolValidationError(f"Argument {key!r} is required and must be a non-empty string.")
    return value


@dataclass(frozen=True, slots=True)
class _ReadParams:
    path: Path
    operation: str


class FilesystemReadTool(ITool):
    """Read a file or list a directory. Every operation is L0 (read-only)."""

    _OPERATIONS = frozenset({"read", "list"})

    def __init__(self, validator: PathValidator) -> None:
        self._validator = validator

    @property
    def name(self) -> str:
        return "filesystem_read"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} "
                f"(supported: {sorted(self._OPERATIONS)})."
            )
        raw_path = _require_str_arg(arguments, "path")

        blocked_reason: str | None = None
        try:
            resolved = self._validator.resolve_and_check(raw_path)
        except PathNotAllowedError as exc:
            blocked_reason = exc.reason
            resolved = exc.resolved_path

        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=RiskTier.L0_READ_ONLY,
            required_permissions=("filesystem.read",),
            audit_target=str(resolved),
            blocked_reason=blocked_reason,
            params=_ReadParams(path=resolved, operation=operation),
        )

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_ReadParams, plan.params)
        if params.operation == "read":
            return self._read(params.path)
        return self._list(params.path)

    def _read(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise ToolExecutionError("Target is not an existing file.")
        if path.stat().st_size > _MAX_READ_BYTES:
            raise ToolExecutionError(f"File exceeds the {_MAX_READ_BYTES}-byte read limit.")
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ToolExecutionError("File is not valid UTF-8 text.") from exc
        return {"path": str(path), "content": content}

    def _list(self, path: Path) -> dict[str, Any]:
        if not path.is_dir():
            raise ToolExecutionError("Target is not an existing directory.")
        entries = sorted(entry.name for entry in path.iterdir())
        return {"path": str(path), "entries": entries}


@dataclass(frozen=True, slots=True)
class _WriteParams:
    path: Path
    operation: str
    content: str | None


class FilesystemWriteTool(ITool):
    """Create/overwrite files, create directories, delete files.

    Tier is per operation AND per state: creating a *new* file or a
    directory is L1 (reversible in spirit); overwriting an *existing*
    file or deleting a file is L2 (destructive to what was there) and so
    requires approval.
    """

    _OPERATIONS = frozenset({"write", "mkdir", "delete"})

    def __init__(self, validator: PathValidator) -> None:
        self._validator = validator

    @property
    def name(self) -> str:
        return "filesystem_write"

    def plan(self, operation: str, arguments: Mapping[str, Any]) -> ToolPlan:
        if operation not in self._OPERATIONS:
            raise ToolValidationError(
                f"Unknown operation {operation!r} for {self.name} "
                f"(supported: {sorted(self._OPERATIONS)})."
            )
        raw_path = _require_str_arg(arguments, "path")
        content: str | None = None
        if operation == "write":
            content = _require_str_arg(arguments, "content")

        blocked_reason: str | None = None
        try:
            resolved = self._validator.resolve_and_check(raw_path)
        except PathNotAllowedError as exc:
            blocked_reason = exc.reason
            resolved = exc.resolved_path

        return ToolPlan(
            tool=self.name,
            operation=operation,
            tier=self._tier_for(operation, resolved, blocked_reason),
            required_permissions=("filesystem.write",),
            audit_target=str(resolved),
            blocked_reason=blocked_reason,
            params=_WriteParams(path=resolved, operation=operation, content=content),
        )

    def _tier_for(self, operation: str, resolved: Path, blocked_reason: str | None) -> RiskTier:
        if operation == "delete":
            return RiskTier.L2_DESTRUCTIVE
        if operation == "mkdir":
            return RiskTier.L1_REVERSIBLE
        # write: overwriting an existing file destroys its old content (L2);
        # a brand-new file is L1. If blocked we couldn't safely stat, so be
        # conservative — but it's DENY either way, so the tier is only
        # informational there.
        if blocked_reason is not None:
            return RiskTier.L2_DESTRUCTIVE
        return RiskTier.L2_DESTRUCTIVE if resolved.exists() else RiskTier.L1_REVERSIBLE

    async def execute(self, plan: ToolPlan) -> dict[str, Any]:
        params = cast(_WriteParams, plan.params)
        if params.operation == "write":
            return self._write(params.path, params.content)
        if params.operation == "mkdir":
            return self._mkdir(params.path)
        return self._delete(params.path)

    def _write(self, path: Path, content: str | None) -> dict[str, Any]:
        if content is None:  # pragma: no cover - plan() guarantees content for write
            raise ToolExecutionError("Write requires content.")
        if not path.parent.is_dir():
            raise ToolExecutionError("Parent directory does not exist.")
        overwritten = path.exists()
        path.write_text(content, encoding="utf-8")
        return {
            "path": str(path),
            "bytes_written": len(content.encode("utf-8")),
            "overwritten": overwritten,
        }

    def _mkdir(self, path: Path) -> dict[str, Any]:
        if path.exists():
            raise ToolExecutionError("Target already exists.")
        path.mkdir(parents=False)
        return {"path": str(path), "created": True}

    def _delete(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise ToolExecutionError("Target is not an existing file (only files may be deleted).")
        path.unlink()
        return {"path": str(path), "deleted": True}
