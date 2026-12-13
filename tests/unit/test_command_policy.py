"""Command policy (Phase 2B2, Task 1/5) — the allowlist and per-command
rules. Pure, no I/O. Tests the boundaries hard: allowlist, metacharacter
rejection, git-push rules, path-arg identification, path-to-executable
refusal.
"""

from __future__ import annotations

import pytest

from backend.core.interfaces import RiskTier
from backend.core.tool_exceptions import ToolValidationError
from backend.security.command_policy import validate_command


class TestAllowlist:
    def test_allowed_program_runs(self) -> None:
        cv = validate_command("ls")
        assert cv.blocked_reason is None
        assert cv.tier is RiskTier.L0_READ_ONLY

    @pytest.mark.parametrize("command", ["curl http://x", "wget http://x", "rm -rf x", "sudo ls"])
    def test_non_allowlisted_program_is_denied(self, command: str) -> None:
        cv = validate_command(command)
        assert cv.blocked_reason is not None
        assert "allowlist" in cv.blocked_reason

    def test_path_to_executable_is_denied(self) -> None:
        cv = validate_command("/usr/bin/rm x")
        assert cv.blocked_reason is not None
        assert "bare name" in cv.blocked_reason

    def test_empty_command_is_validation_error(self) -> None:
        with pytest.raises(ToolValidationError):
            validate_command("   ")


class TestMetacharacterRejection:
    @pytest.mark.parametrize(
        "command",
        [
            "ls ; rm -rf x",  # chaining
            "cat a | cat b",  # pipe
            "ls && rm x",  # and
            "ls || rm x",  # or
            "echo $(whoami)",  # command substitution
            "echo `whoami`",  # backtick substitution
            "cat a > b",  # redirection
            "cat < a",  # redirection
            "ls & ",  # background
        ],
    )
    def test_shell_metacharacters_refused(self, command: str) -> None:
        cv = validate_command(command)
        assert cv.blocked_reason is not None
        assert "metacharacter" in cv.blocked_reason

    def test_quoted_parens_without_substitution_are_allowed(self) -> None:
        # python code with parens is fine (only "$(" is command substitution;
        # bare parens are not rejected). Program is allowlisted, so it passes.
        cv = validate_command("python3 -c 'print(1)'")
        assert cv.blocked_reason is None


class TestGitRules:
    def test_status_is_l0(self) -> None:
        assert validate_command("git status").tier is RiskTier.L0_READ_ONLY

    def test_add_is_l1_and_marks_paths(self) -> None:
        cv = validate_command("git add src/app.py")
        assert cv.tier is RiskTier.L1_REVERSIBLE
        assert cv.path_args == ("src/app.py",)

    def test_push_feature_branch_is_l2(self) -> None:
        cv = validate_command("git push origin my-feature")
        assert cv.blocked_reason is None
        assert cv.tier is RiskTier.L2_DESTRUCTIVE

    @pytest.mark.parametrize("branch", ["main", "master"])
    def test_push_to_protected_branch_is_denied(self, branch: str) -> None:
        cv = validate_command(f"git push origin {branch}")
        assert cv.blocked_reason is not None
        assert "protected branch" in cv.blocked_reason

    def test_push_refspec_to_main_is_denied(self) -> None:
        cv = validate_command("git push origin HEAD:main")
        assert cv.blocked_reason is not None
        assert "protected branch" in cv.blocked_reason

    def test_push_force_is_denied(self) -> None:
        cv = validate_command("git push --force origin my-feature")
        assert cv.blocked_reason is not None
        assert "force" in cv.blocked_reason

    def test_bare_push_is_denied_ambiguous_target(self) -> None:
        cv = validate_command("git push")
        assert cv.blocked_reason is not None

    def test_unknown_git_subcommand_denied(self) -> None:
        cv = validate_command("git reset --hard HEAD")
        assert cv.blocked_reason is not None
        assert "sub-command" in cv.blocked_reason

    def test_git_without_subcommand_denied(self) -> None:
        assert validate_command("git").blocked_reason is not None


class TestPathArgIdentification:
    def test_cat_positional_is_a_path(self) -> None:
        assert validate_command("cat notes/a.txt").path_args == ("notes/a.txt",)

    def test_flags_are_not_paths(self) -> None:
        assert validate_command("ls -la").path_args == ()

    def test_python_script_is_a_path(self) -> None:
        assert validate_command("python3 run.py").path_args == ("run.py",)

    def test_python_dash_c_has_no_path_arg(self) -> None:
        # -c carries code, not a path — an interpreter can still open any
        # path internally (documented limit), so this is L2 (approval).
        cv = validate_command("python3 -c 'x=1'")
        assert cv.path_args == ()
        assert cv.tier is RiskTier.L2_DESTRUCTIVE

    def test_package_manager_args_are_not_treated_as_paths(self) -> None:
        # npm install <pkg> — args are package names, not paths; L2 (network).
        cv = validate_command("npm install express")
        assert cv.path_args == ()
        assert cv.tier is RiskTier.L2_DESTRUCTIVE
