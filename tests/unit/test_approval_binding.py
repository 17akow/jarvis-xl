"""Approval binding (Phase 2B2, Task 0B/5): a response must echo the exact
request_id of the request it answers; a mismatched/stale/absent id is
treated as no-answer (denied, fail secure). Proves an approval for one
request can't approve another.

Uses a fake WebSocket — request_approval only needs send_text/receive_text.
"""

from __future__ import annotations

import json

import pytest

from backend.api.approval import request_approval
from backend.api.ws_protocol import ApprovalRequestData, ApprovalRequestMessage


def _request() -> ApprovalRequestMessage:
    return ApprovalRequestMessage(
        data=ApprovalRequestData(kind="tool_execution", title="t: op", reason="because")
    )


class _Client:
    """Fake WS. Captures the sent request and replies according to policy:
    by default echoes the request's id; ``override_id`` forces a wrong id.
    """

    def __init__(self, *, approved: bool, override_id: str | None = None) -> None:
        self.approved = approved
        self.override_id = override_id
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def receive_text(self) -> str:
        sent_id = self.sent[-1]["data"]["request_id"]
        rid = self.override_id if self.override_id is not None else sent_id
        return json.dumps(
            {"type": "approval_response", "data": {"approved": self.approved, "request_id": rid}}
        )


class TestBinding:
    @pytest.mark.asyncio
    async def test_matching_id_and_approved_is_approved(self) -> None:
        client = _Client(approved=True)
        outcome = await request_approval(client, _request(), timeout_seconds=5)  # type: ignore[arg-type]
        assert outcome == "approved"
        # A non-empty id was actually sent (the primitive minted one).
        assert client.sent[-1]["data"]["request_id"] != ""

    @pytest.mark.asyncio
    async def test_mismatched_id_is_denied_even_when_approved_true(self) -> None:
        client = _Client(approved=True, override_id="some-other-request-id")
        outcome = await request_approval(client, _request(), timeout_seconds=5)  # type: ignore[arg-type]
        assert outcome == "denied"

    @pytest.mark.asyncio
    async def test_empty_id_is_denied(self) -> None:
        client = _Client(approved=True, override_id="")
        outcome = await request_approval(client, _request(), timeout_seconds=5)  # type: ignore[arg-type]
        assert outcome == "denied"


class _StaleReplayClient:
    """Answers EVERY request with the id it saw on the FIRST request —
    modelling a stale/replayed approval meant for request A arriving for
    request B.
    """

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._frozen_id: str | None = None

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))
        if self._frozen_id is None:
            self._frozen_id = self.sent[-1]["data"]["request_id"]

    async def receive_text(self) -> str:
        return json.dumps(
            {"type": "approval_response", "data": {"approved": True, "request_id": self._frozen_id}}
        )


class TestApprovalForAcannotApproveB:
    @pytest.mark.asyncio
    async def test_stale_approval_for_a_does_not_approve_b(self) -> None:
        client = _StaleReplayClient()

        # Request A: the reply carries A's id -> approved.
        outcome_a = await request_approval(client, _request(), timeout_seconds=5)  # type: ignore[arg-type]
        assert outcome_a == "approved"

        # Request B: the client replays A's (now stale) id -> must be denied,
        # NOT approved, even though approved=True.
        outcome_b = await request_approval(client, _request(), timeout_seconds=5)  # type: ignore[arg-type]
        assert outcome_b == "denied"
