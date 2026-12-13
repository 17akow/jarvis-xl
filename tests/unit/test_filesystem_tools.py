"""The two filesystem tools (Phase 2B, Task 6/8): real read/write/delete/
mkdir in a temp workspace, tier classification, and typed-input rejection.
Tools are exercised directly (plan + execute) here; the governance
wrapping is covered in test_tool_manager.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core.interfaces import RiskTier
from backend.core.tool_exceptions import ToolExecutionError, ToolValidationError
from backend.security.blocklist import PathValidator
from backend.tools.filesystem import FilesystemReadTool, FilesystemWriteTool


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    return tmp_path


@pytest.fixture
def validator(workspace: Path) -> PathValidator:
    return PathValidator(allowed_roots=(workspace,), base_dir=workspace)


@pytest.fixture
def read_tool(validator: PathValidator) -> FilesystemReadTool:
    return FilesystemReadTool(validator)


@pytest.fixture
def write_tool(validator: PathValidator) -> FilesystemWriteTool:
    return FilesystemWriteTool(validator)


class TestReadTool:
    @pytest.mark.asyncio
    async def test_read_returns_content_and_is_l0(self, read_tool: FilesystemReadTool) -> None:
        plan = read_tool.plan("read", {"path": "a.txt"})
        assert plan.tier is RiskTier.L0_READ_ONLY
        assert plan.blocked_reason is None
        result = await read_tool.execute(plan)
        assert result["content"] == "hello"

    @pytest.mark.asyncio
    async def test_list_returns_entries(self, read_tool: FilesystemReadTool) -> None:
        plan = read_tool.plan("list", {"path": "."})
        result = await read_tool.execute(plan)
        assert set(result["entries"]) >= {"a.txt", "sub"}

    def test_unknown_operation_rejected(self, read_tool: FilesystemReadTool) -> None:
        with pytest.raises(ToolValidationError):
            read_tool.plan("delete", {"path": "a.txt"})

    def test_missing_path_argument_rejected(self, read_tool: FilesystemReadTool) -> None:
        with pytest.raises(ToolValidationError):
            read_tool.plan("read", {})

    def test_non_string_path_rejected(self, read_tool: FilesystemReadTool) -> None:
        with pytest.raises(ToolValidationError):
            read_tool.plan("read", {"path": 123})

    def test_blocked_path_becomes_blocked_reason_not_raise(
        self, read_tool: FilesystemReadTool
    ) -> None:
        plan = read_tool.plan("read", {"path": "~/.ssh/id_rsa"})
        assert plan.blocked_reason is not None
        assert "SSH" in plan.blocked_reason

    @pytest.mark.asyncio
    async def test_read_missing_file_is_execution_error(
        self, read_tool: FilesystemReadTool
    ) -> None:
        plan = read_tool.plan("read", {"path": "nope.txt"})
        with pytest.raises(ToolExecutionError):
            await read_tool.execute(plan)


class TestWriteToolTiers:
    def test_new_file_write_is_l1(self, write_tool: FilesystemWriteTool) -> None:
        plan = write_tool.plan("write", {"path": "new.txt", "content": "x"})
        assert plan.tier is RiskTier.L1_REVERSIBLE

    def test_overwrite_existing_file_is_l2(self, write_tool: FilesystemWriteTool) -> None:
        plan = write_tool.plan("write", {"path": "a.txt", "content": "x"})
        assert plan.tier is RiskTier.L2_DESTRUCTIVE

    def test_mkdir_is_l1(self, write_tool: FilesystemWriteTool) -> None:
        assert write_tool.plan("mkdir", {"path": "d"}).tier is RiskTier.L1_REVERSIBLE

    def test_delete_is_l2(self, write_tool: FilesystemWriteTool) -> None:
        assert write_tool.plan("delete", {"path": "a.txt"}).tier is RiskTier.L2_DESTRUCTIVE

    def test_write_without_content_rejected(self, write_tool: FilesystemWriteTool) -> None:
        with pytest.raises(ToolValidationError):
            write_tool.plan("write", {"path": "new.txt"})


class TestWriteToolExecution:
    @pytest.mark.asyncio
    async def test_write_creates_file(
        self, write_tool: FilesystemWriteTool, workspace: Path
    ) -> None:
        plan = write_tool.plan("write", {"path": "new.txt", "content": "data"})
        result = await write_tool.execute(plan)
        assert (workspace / "new.txt").read_text() == "data"
        assert result["overwritten"] is False

    @pytest.mark.asyncio
    async def test_mkdir_creates_directory(
        self, write_tool: FilesystemWriteTool, workspace: Path
    ) -> None:
        plan = write_tool.plan("mkdir", {"path": "made"})
        await write_tool.execute(plan)
        assert (workspace / "made").is_dir()

    @pytest.mark.asyncio
    async def test_delete_removes_file(
        self, write_tool: FilesystemWriteTool, workspace: Path
    ) -> None:
        plan = write_tool.plan("delete", {"path": "a.txt"})
        await write_tool.execute(plan)
        assert not (workspace / "a.txt").exists()

    @pytest.mark.asyncio
    async def test_delete_missing_file_is_execution_error(
        self, write_tool: FilesystemWriteTool
    ) -> None:
        plan = write_tool.plan("delete", {"path": "nope.txt"})
        with pytest.raises(ToolExecutionError):
            await write_tool.execute(plan)
