"""The one shared approval mechanism (Phase 2B, Task 0).

Extracted from 2A2's ``routes._ask_for_approval``. Investigation finding:
that function's *mechanism* — send a question over the WS, block on the
answer, handle timeout / malformed / disconnect — generalized cleanly;
only three things were provider-switch-specific and are now lifted out:
(1) the hardcoded provider name, (2) the message payload shape (now
generalized in ``ws_protocol.ApprovalRequestData``), and (3) the
*interpretation* of a timeout. This primitive returns the raw 3-way
outcome and lets each caller interpret it — which is essential, because
the two callers must interpret a timeout OPPOSITELY:

  - provider-switch (chat): timeout -> fall back to the default provider
    and tell the user (a timeout is a mild inconvenience).
  - tool execution: timeout -> DENY, do not run (SECURITY.md §2/§22
    "Fail Secure" — for a privileged action, "no clear yes" means no).

So the primitive deliberately does NOT bake in what a timeout means.
Both callers use this exact function: the chat route calls it directly;
the Tool Manager reaches it through an injected callback (see
``backend/api/routes.py``'s ``_make_tool_approval_callback``), keeping
the manager transport-agnostic.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Literal

from fastapi import WebSocket
from pydantic import ValidationError

from backend.api.ws_protocol import ApprovalRequestMessage, ApprovalResponseMessage

logger = logging.getLogger(__name__)

ApprovalOutcome = Literal["approved", "denied", "timed_out"]


async def request_approval(
    websocket: WebSocket,
    request: ApprovalRequestMessage,
    *,
    timeout_seconds: float,
) -> ApprovalOutcome:
    """Send an approval request and block on the client's answer.

    Returns the raw outcome; the caller decides what each means.
    Failure handling:
      - no answer within ``timeout_seconds`` -> ``"timed_out"``.
      - a malformed / non-approval-response reply -> ``"denied"`` (a
        garbled answer is never taken as a yes).
      - a reply whose ``request_id`` doesn't match the one we sent ->
        ``"denied"`` (2B2 Task 0B: an approval is bound to the exact
        request it answers, so a stale or spoofed reply for a different
        request cannot approve this one — fail secure).
      - ``WebSocketDisconnect`` propagates to the caller's connection
        loop; there is no separately spawned task here to leak.

    This function OWNS the request-id lifecycle: it mints a fresh id,
    stamps it on the outgoing message, and validates the reply against
    it. Callers build the message without an id.
    """
    request_id = uuid.uuid4().hex
    outgoing = request.model_copy(
        update={"data": request.data.model_copy(update={"request_id": request_id})}
    )
    logger.info(
        "approval requested",
        extra={"event": "ApprovalRequested", "kind": request.data.kind, "request_id": request_id},
    )
    await websocket.send_text(outgoing.model_dump_json())

    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=timeout_seconds)
    except TimeoutError:
        logger.info(
            "approval timed out",
            extra={
                "event": "ApprovalTimedOut",
                "kind": request.data.kind,
                "request_id": request_id,
            },
        )
        return "timed_out"

    try:
        response = ApprovalResponseMessage.model_validate_json(raw)
    except ValidationError:
        logger.info(
            "malformed approval response, treated as denial",
            extra={"event": "ApprovalMalformed", "kind": request.data.kind},
        )
        return "denied"

    if response.data.request_id != request_id:
        # Stale or mismatched: a reply meant for a different request (or
        # a spoof). Never let it approve this one.
        logger.warning(
            "approval id mismatch, treated as denial",
            extra={
                "event": "ApprovalIdMismatch",
                "kind": request.data.kind,
                "expected": request_id,
                "received": response.data.request_id,
            },
        )
        return "denied"

    outcome: ApprovalOutcome = "approved" if response.data.approved else "denied"
    logger.info(
        "approval decided",
        extra={
            "event": "ApprovalApproved" if outcome == "approved" else "ApprovalDenied",
            "kind": request.data.kind,
            "request_id": request_id,
        },
    )
    return outcome
