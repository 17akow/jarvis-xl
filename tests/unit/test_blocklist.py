"""The hard filesystem boundary (Phase 2B, Task 2/8) — tested HARD, since
this is the point of the phase. Uses real temp dirs and a real symlink
(not mocks) so the resolution logic is exercised for real.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.security import blocklist as blocklist_module
from backend.security.blocklist import PathNotAllowedError, PathValidator


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.txt").write_text("hello", encoding="utf-8")
    return tmp_path


@pytest.fixture
def validator(workspace: Path) -> PathValidator:
    return PathValidator(allowed_roots=(workspace,), base_dir=workspace)


class TestWorkspaceContainment:
    def test_file_inside_root_is_allowed(self, validator: PathValidator, workspace: Path) -> None:
        resolved = validator.resolve_and_check("notes/a.txt")
        assert resolved == (workspace / "notes" / "a.txt").resolve()

    def test_absolute_path_outside_root_is_denied(self, validator: PathValidator) -> None:
        with pytest.raises(PathNotAllowedError, match="outside the allowed workspace"):
            validator.resolve_and_check("/etc/hosts")

    def test_home_directory_is_denied(self, validator: PathValidator) -> None:
        with pytest.raises(PathNotAllowedError):
            validator.resolve_and_check("~")


class TestPathTraversal:
    def test_dotdot_escaping_the_root_is_denied(
        self, validator: PathValidator, workspace: Path
    ) -> None:
        # Resolves to workspace.parent/secret -> outside the root.
        with pytest.raises(PathNotAllowedError, match="outside the allowed workspace"):
            validator.resolve_and_check("../../etc/passwd")

    def test_symlink_pointing_outside_the_root_is_denied(
        self, validator: PathValidator, workspace: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path.parent / "jarvis_outside_target.txt"
        outside.write_text("secret", encoding="utf-8")
        link = workspace / "escape_link"
        try:
            link.symlink_to(outside)
        except OSError:  # pragma: no cover - symlinks unsupported on this platform
            pytest.skip("platform does not support symlinks")

        # The link name is inside the root, but its RESOLVED real target is
        # not — resolution must catch it.
        with pytest.raises(PathNotAllowedError, match="outside the allowed workspace"):
            validator.resolve_and_check("escape_link")

        outside.unlink()


class TestCredentialBlocklist:
    """These patterns are denied even when the root is set wide enough to
    contain them — proving the credential blocklist is independent of the
    workspace check (defense in depth).
    """

    @pytest.mark.parametrize(
        ("relpath", "match"),
        [
            (".env", r"\.env"),
            (".env.local", r"\.env"),
            (".ssh/id_rsa", "SSH"),
            (".aws/credentials", "AWS"),
            (".netrc", "netrc"),
            (".git-credentials", "git credentials"),
            ("secret.pem", "private key"),
            ("server.key", "private key"),
        ],
    )
    def test_credential_paths_denied_even_inside_root(
        self, tmp_path: Path, relpath: str, match: str
    ) -> None:
        # Root is the temp dir; the credential file sits *inside* it, yet
        # is still denied by the credential blocklist, not the containment
        # check.
        validator = PathValidator(allowed_roots=(tmp_path,), base_dir=tmp_path)
        with pytest.raises(PathNotAllowedError, match=match):
            validator.resolve_and_check(relpath)

    def test_real_home_ssh_is_denied(self, validator: PathValidator) -> None:
        with pytest.raises(PathNotAllowedError, match="SSH"):
            validator.resolve_and_check("~/.ssh/id_rsa")


class TestNoConfigBypass:
    """The credential blocklist must require a SOURCE change to weaken —
    no env var, no config, no runtime setter. These tests document (and
    lock in) that there is no such lever.
    """

    def test_credential_check_is_a_module_constant_not_config(self) -> None:
        # The function reads no os.environ and there is no setter to
        # register/remove patterns. We assert the security module exposes
        # no obvious disable surface.
        for forbidden in ("disable", "set_blocklist", "add_allowed", "remove", "configure"):
            assert not hasattr(blocklist_module, forbidden)

    def test_ssh_denied_regardless_of_allowed_roots(self, tmp_path: Path) -> None:
        # Even a validator constructed with the home dir as an allowed root
        # (which one must never do) still cannot reach ~/.ssh — the
        # credential blocklist is not a function of the roots.
        home = Path.home()
        validator = PathValidator(allowed_roots=(home,), base_dir=home)
        with pytest.raises(PathNotAllowedError, match="SSH"):
            validator.resolve_and_check(str(home / ".ssh" / "id_rsa"))
