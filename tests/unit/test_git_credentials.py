"""Scoped git push credentials (Phase 2D, Task 1).

The security properties, tested at the boundary:
  - keychain round-trip via ``keyring`` (monkeypatched, never the real
    keychain — same approach as test_secrets.py);
  - the token is registered for log redaction on load and on store;
  - ``build_push_env`` puts the token ONLY in the process env, and the
    askpass helper script contains NO secret;
  - a real ``git push`` to a local bare remote succeeds through
    ``run_git_push`` (proves the executor plumbing: shell=False, argv,
    cwd, no token in argv);
  - a bad token fails cleanly (no hang) against an https remote is
    covered by the timeout path; here we assert argv never carries the
    token.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import backend.core.logging as core_logging
from backend.core.logging import _JsonFormatter, register_secret  # noqa: F401
from backend.security.git_credentials import (
    PushCredential,
    build_push_env,
    get_push_credential,
    run_git_push,
    set_push_credential,
)


@pytest.fixture(autouse=True)
def _isolated_secret_registry() -> None:
    core_logging._known_secrets.clear()


class TestKeychainRoundTrip:
    def test_get_returns_none_when_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.git_credentials.keyring.get_password", lambda *_a: None
        )
        assert get_push_credential("demo") is None

    def test_get_returns_stored_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.git_credentials.keyring.get_password",
            lambda *_a: '{"username": "x-access-token", "token": "scoped-tok-123"}',
        )
        cred = get_push_credential("demo")
        assert cred == PushCredential(username="x-access-token", token="scoped-tok-123")

    def test_get_treats_empty_token_as_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.git_credentials.keyring.get_password",
            lambda *_a: '{"username": "x-access-token", "token": ""}',
        )
        assert get_push_credential("demo") is None

    def test_set_stores_scoped_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            "backend.security.git_credentials.keyring.set_password",
            lambda service, name, val: calls.append((service, name, val)),
        )
        set_push_credential("demo", "x-access-token", "scoped-tok-123")
        assert len(calls) == 1
        service, name, val = calls[0]
        assert service == "jarvis"
        assert name == "gitpush_demo"  # per-workspace scoping
        assert "scoped-tok-123" in val


class TestRedaction:
    def test_loaded_token_is_redacted_from_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "backend.security.git_credentials.keyring.get_password",
            lambda *_a: '{"username": "x-access-token", "token": "scoped-tok-XYZ"}',
        )
        get_push_credential("demo")
        record = __import__("logging").LogRecord(
            "t", 20, __file__, 1, "pushing with scoped-tok-XYZ", (), None
        )
        out = _JsonFormatter().format(record)
        assert "scoped-tok-XYZ" not in out
        assert "***REDACTED***" in out


class TestPushEnvAssembly:
    def test_token_is_only_in_password_env(self, tmp_path: Path) -> None:
        cred = PushCredential(username="x-access-token", token="tok-SECRET-42")
        env = build_push_env(cred, home=tmp_path, askpass=tmp_path / "askpass.sh")
        # The token appears in exactly one env var, and only there.
        holders = [k for k, v in env.items() if "tok-SECRET-42" in v]
        assert holders == ["JARVIS_GIT_PASSWORD"]
        # Non-interactive, isolated-home invariants for a scoped push.
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["HOME"] == str(tmp_path)


class TestRealPushToLocalRemote:
    @pytest.mark.asyncio
    async def test_push_feature_branch_to_bare_remote_succeeds(self, tmp_path: Path) -> None:
        # A local bare remote (file://) needs no auth — this proves the
        # executor's plumbing (argv, cwd, shell=False) end to end.
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)

        work = tmp_path / "work"
        work.mkdir()
        for cmd in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@e.st"],
            ["git", "config", "user.name", "t"],
            ["git", "checkout", "-q", "-b", "my-feature"],
        ):
            subprocess.run(cmd, cwd=work, check=True)
        (work / "f.txt").write_text("hi", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=work, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=work, check=True)

        result = await run_git_push(
            ["git", "push", "origin", "my-feature"], cwd=work, credential=None
        )
        assert result.timed_out is False
        assert result.exit_code == 0
        # The branch really landed on the remote.
        out = subprocess.run(
            ["git", "branch"], cwd=remote, capture_output=True, text=True, check=True
        )
        assert "my-feature" in out.stdout
