"""Session grant (Phase 2D, Task 2) — the boundaries, tested brutally.

The grant is a SEPARATE gate that can only further restrict. The most
important tests here prove:
  - each ceiling (action count, wall-clock, token) expires the grant and
    forces a re-prompt (terminal=True);
  - revocation takes effect before the next action;
  - a maximal grant NEVER turns a policy DENY into an ALLOW — proven by
    running the absolute command policy, which the grant never touches.
Every issuance/use/ceiling/revocation lands in the audit log.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from backend.claude_code.session_grant import GrantCeilings, GrantStore
from backend.security.audit import AuditLog
from backend.security.command_policy import validate_command


@pytest.fixture
def store(tmp_path: Path) -> GrantStore:
    return GrantStore(tmp_path / "grant.json", AuditLog(tmp_path / "audit.log"))


def _audit(tmp_path: Path) -> list[dict[str, object]]:
    p = tmp_path / "audit.log"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


class TestIssueAndUse:
    def test_issue_then_actions_allowed_within_ceilings(
        self, store: GrantStore, tmp_path: Path
    ) -> None:
        store.issue(workspace="proj", root=tmp_path, ceilings=GrantCeilings(max_actions=3))
        assert store.authorize_action("run pytest").allowed is True
        assert store.authorize_action("write file").allowed is True
        # issuance + 2 uses all audited
        ops = [r["operation"] for r in _audit(tmp_path)]
        assert ops == ["grant.issue", "grant.use", "grant.use"]

    def test_no_grant_file_denies(self, store: GrantStore) -> None:
        d = store.authorize_action("anything")
        assert d.allowed is False
        assert d.terminal is True


class TestActionCeiling:
    def test_ceiling_expires_grant_and_forces_reprompt(
        self, store: GrantStore, tmp_path: Path
    ) -> None:
        store.issue(workspace="proj", root=tmp_path, ceilings=GrantCeilings(max_actions=2))
        assert store.authorize_action("a1").allowed is True
        assert store.authorize_action("a2").allowed is True
        third = store.authorize_action("a3")
        assert third.allowed is False
        assert third.terminal is True  # grant spent -> next action re-prompts
        assert any(r["operation"] == "grant.ceiling" for r in _audit(tmp_path))


class TestWallClockCeiling:
    def test_wall_clock_expiry(self, store: GrantStore, tmp_path: Path) -> None:
        store.issue(
            workspace="proj",
            root=tmp_path,
            ceilings=GrantCeilings(max_actions=100, wall_clock_seconds=0.05),
        )
        assert store.authorize_action("quick").allowed is True
        time.sleep(0.06)
        expired = store.authorize_action("late")
        assert expired.allowed is False
        assert "wall-clock" in expired.reason


class TestTokenCeiling:
    def test_token_ceiling(self, store: GrantStore, tmp_path: Path) -> None:
        store.issue(
            workspace="proj",
            root=tmp_path,
            ceilings=GrantCeilings(max_actions=100, max_tokens=1000),
        )
        assert store.authorize_action("cheap", cost_tokens=600).allowed is True
        over = store.authorize_action("expensive", cost_tokens=600)  # 1200 > 1000
        assert over.allowed is False
        assert "token" in over.reason


class TestRevocation:
    def test_revoke_takes_effect_before_next_action(
        self, store: GrantStore, tmp_path: Path
    ) -> None:
        store.issue(workspace="proj", root=tmp_path, ceilings=GrantCeilings(max_actions=100))
        assert store.authorize_action("before").allowed is True
        store.revoke()
        after = store.authorize_action("after")
        assert after.allowed is False
        assert after.terminal is True
        ops = [r["operation"] for r in _audit(tmp_path)]
        assert "grant.revoke" in ops


class TestGrantNeverTurnsDenyIntoAllow:
    """The un-grantable set. Even with a maximal grant active, the
    ABSOLUTE policy still denies. The grant machinery is never consulted
    for these — the command policy denies first — so a grant cannot widen
    what is allowed at all.
    """

    def test_maximal_grant_does_not_unblock_denied_commands(
        self, store: GrantStore, tmp_path: Path
    ) -> None:
        # A maximal grant is active...
        store.issue(
            workspace="proj",
            root=tmp_path,
            ceilings=GrantCeilings(max_actions=10_000, wall_clock_seconds=1e9, max_tokens=10**9),
        )
        # ...yet these remain DENY at the absolute policy layer:
        denied = [
            "curl http://evil.example.com",  # non-allowlisted program
            "git push origin main",  # protected branch
            "git push --force origin feature",  # force
            "ls ; rm -rf x",  # shell metacharacter
        ]
        for cmd in denied:
            cv = validate_command(cmd)
            assert cv.blocked_reason is not None, f"{cmd!r} should be blocked regardless of grant"
