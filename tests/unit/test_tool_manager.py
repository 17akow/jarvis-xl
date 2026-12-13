"""Tool Manager orchestration (Phase 2B, Task 5/8): the governance choke
point. Verifies every path — L0 auto-run, L2 approval (approved/denied/
no-callback), blocklist DENY (un-approvable even if a callback WOULD
approve), validation error, unknown tool — and that each path writes an
audit record and returns the TOOLS.md §23 envelope.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.core.interfaces import ToolApprovalRequest
from backend.managers.tool_manager import ToolManager
from backend.security.audit import AuditLog
from backend.security.blocklist import PathValidator
from backend.tools.filesystem import FilesystemReadTool, FilesystemWriteTool


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    return tmp_path


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    # A path OUTSIDE the workspace so the audit file itself is never a tool
    # target in these tests.
    return tmp_path.parent / f"{tmp_path.name}-audit.log"


@pytest.fixture
def manager(workspace: Path, audit_path: Path) -> ToolManager:
    validator = PathValidator(allowed_roots=(workspace,), base_dir=workspace)
    tools = {t.name: t for t in (FilesystemReadTool(validator), FilesystemWriteTool(validator))}
    return ToolManager(tools=tools, audit_log=AuditLog(audit_path))


def _audit_records(audit_path: Path) -> list[dict[str, object]]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text().splitlines()]


async def _approve(_req: ToolApprovalRequest) -> bool:
    return True


async def _deny(_req: ToolApprovalRequest) -> bool:
    return False


class TestL0AutoRun:
    @pytest.mark.asyncio
    async def test_read_runs_without_approval_and_audits_allow(
        self, manager: ToolManager, audit_path: Path
    ) -> None:
        env = await manager.invoke("filesystem_read", "read", {"path": "a.txt"})
        assert env["status"] == "success"
        assert env["result"]["content"] == "hello"  # type: ignore[index]

        (record,) = _audit_records(audit_path)
        assert record["decision"] == "allow"
        assert record["outcome"] == "success"


class TestL2Approval:
    @pytest.mark.asyncio
    async def test_delete_approved_runs_and_audits_approved(
        self, manager: ToolManager, workspace: Path, audit_path: Path
    ) -> None:
        env = await manager.invoke(
            "filesystem_write", "delete", {"path": "a.txt"}, approval_callback=_approve
        )
        assert env["status"] == "success"
        assert not (workspace / "a.txt").exists()
        (record,) = _audit_records(audit_path)
        assert record["decision"] == "approved"
        assert record["outcome"] == "success"

    @pytest.mark.asyncio
    async def test_delete_denied_does_not_run_and_audits_denied(
        self, manager: ToolManager, workspace: Path, audit_path: Path
    ) -> None:
        env = await manager.invoke(
            "filesystem_write", "delete", {"path": "a.txt"}, approval_callback=_deny
        )
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]
        assert (workspace / "a.txt").exists()  # NOT deleted
        (record,) = _audit_records(audit_path)
        assert record["decision"] == "denied"
        assert record["outcome"] == "refused"

    @pytest.mark.asyncio
    async def test_no_callback_means_denied_fail_secure(
        self, manager: ToolManager, workspace: Path
    ) -> None:
        # REQUIRE_APPROVAL with no way to ask => do not run (fail secure).
        env = await manager.invoke("filesystem_write", "delete", {"path": "a.txt"})
        assert env["status"] == "error"
        assert (workspace / "a.txt").exists()


class TestBlocklistCannotBeApproved:
    @pytest.mark.asyncio
    async def test_blocked_path_denied_even_with_approving_callback(
        self, manager: ToolManager, audit_path: Path
    ) -> None:
        """The critical property: a blocklisted operation is DENY, and an
        approving callback CANNOT override it. The callback must never even
        be consulted.
        """
        callback_calls = 0

        async def counting_approve(_req: ToolApprovalRequest) -> bool:
            nonlocal callback_calls
            callback_calls += 1
            return True

        env = await manager.invoke(
            "filesystem_read",
            "read",
            {"path": "~/.ssh/id_rsa"},
            approval_callback=counting_approve,
        )

        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]
        assert callback_calls == 0  # never asked — blocked is un-approvable
        (record,) = _audit_records(audit_path)
        assert record["decision"] == "blocked"
        assert record["outcome"] == "refused"

    @pytest.mark.asyncio
    async def test_write_to_env_file_is_blocked(self, manager: ToolManager) -> None:
        env = await manager.invoke(
            "filesystem_write",
            "write",
            {"path": ".env", "content": "X=1"},
            approval_callback=_approve,
        )
        assert env["status"] == "error"
        assert env["error"]["type"] == "PermissionError"  # type: ignore[index]


class TestValidationAndUnknown:
    @pytest.mark.asyncio
    async def test_unknown_tool_returns_validation_error(self, manager: ToolManager) -> None:
        env = await manager.invoke("no_such_tool", "read", {"path": "a.txt"})
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"  # type: ignore[index]

    @pytest.mark.asyncio
    async def test_malformed_args_audited_as_refused(
        self, manager: ToolManager, audit_path: Path
    ) -> None:
        env = await manager.invoke("filesystem_read", "read", {})  # missing path
        assert env["status"] == "error"
        assert env["error"]["type"] == "ValidationError"  # type: ignore[index]
        (record,) = _audit_records(audit_path)
        assert record["outcome"] == "refused"


class TestOutputRedaction:
    @pytest.mark.asyncio
    async def test_registered_secret_is_stripped_from_read_output(
        self, manager: ToolManager, workspace: Path
    ) -> None:
        """Found live (2B bug hunt): reading a workspace file that contains
        a registered secret returned it verbatim over the WS. Output must
        be redacted (SECURITY.md §19), same as the audit log already was.
        """
        import backend.core.logging as core_logging

        (workspace / "leaky.txt").write_text("token=SECRET-XYZ-999 end", encoding="utf-8")
        core_logging._known_secrets.clear()
        core_logging.register_secret("SECRET-XYZ-999")
        try:
            env = await manager.invoke("filesystem_read", "read", {"path": "leaky.txt"})
        finally:
            core_logging._known_secrets.clear()

        content = env["result"]["content"]  # type: ignore[index]
        assert "SECRET-XYZ-999" not in content
        assert "***REDACTED***" in content


class TestEnvelopeShape:
    @pytest.mark.asyncio
    async def test_success_envelope_matches_tools_md_23(self, manager: ToolManager) -> None:
        env = await manager.invoke("filesystem_read", "read", {"path": "a.txt"})
        assert set(env) == {"status", "tool", "result", "execution_time_ms"}
        assert env["status"] == "success"
        assert env["tool"] == "filesystem_read"
        assert isinstance(env["execution_time_ms"], int)

    @pytest.mark.asyncio
    async def test_error_envelope_matches_tools_md_23(self, manager: ToolManager) -> None:
        env = await manager.invoke("no_such_tool", "read", {"path": "a.txt"})
        assert set(env) == {"status", "tool", "error"}
        assert set(env["error"]) == {"type", "message"}  # type: ignore[arg-type]
