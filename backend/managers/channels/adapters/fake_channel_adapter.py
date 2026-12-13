"""An in-memory adapter with no network (COWORK_ZONE.md §17).

§17: "Every adapter ships a fake." Not as a courtesy to tests — as the
thing that makes the integration suite's "full inbound->outbound path
with zero real API calls" possible at all.

**It ships in ``backend/`` rather than ``tests/fixtures/``**, which
departs from where this repo's other fakes live (``FakeProvider``,
``vector_store_fake``). Two reasons. §17 says an adapter *ships* a fake,
which reads as alongside; and Phase 0 already placed ``EchoAgent`` — the
same kind of stand-in — in ``backend/managers/cowork/worker.py``. A fake
under ``tests/`` is also unavailable to anything but tests, and a
deterministic channel is genuinely useful for a local dry run of a zone
with no credentials at all.

**What "behaves identically from the caller's side" means here.** It
returns the same ``Result`` types with the same error codes, declares a
real capability set, and enforces it. What it does *not* do is imitate
Telegram's payload schema — it normalizes its own. An adapter's whole
job is that callers cannot tell vendors apart, so a fake that copied one
vendor's wire format would be testing the wrong seam.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from backend.core.interfaces import (
    ChannelCapability,
    ChannelErrorCode,
    ChannelMessage,
    ChannelName,
    ConversationKind,
    HealthReport,
    IChannelAdapter,
    InboundCallback,
    InboundMessage,
    MessageDirection,
    SendReceipt,
    SendRequest,
)
from backend.core.result import ErrorResult, Ok, Result

DEFAULT_CAPABILITIES = frozenset(
    {
        ChannelCapability.SEND_TEXT,
        ChannelCapability.READ_THREAD,
        ChannelCapability.EDIT_MESSAGE,
        ChannelCapability.DELETE_MESSAGE,
        ChannelCapability.INLINE_BUTTONS,
    }
)
"""What this fake declares, which is exactly what it implements — the
same rule the real adapters follow. Edit and delete joined the set when
the methods did; declaring them earlier would have reproduced, in the
test double, the Phase 1 mistake §26.7 records."""


class FakeChannelAdapter(IChannelAdapter):
    """Deterministic, in-memory, no I/O.

    ``sent``, ``edited`` and ``deleted`` record everything that went
    out, so a test can assert what happened rather than that it was
    attempted. ``fail_next_send`` and ``fail_next_delete`` make the
    vendor reject one call, which is how the reservation-release path and
    the recall path's edit fallback get exercised without a network.
    """

    def __init__(
        self,
        *,
        channel: ChannelName = ChannelName.TELEGRAM,
        capabilities: frozenset[ChannelCapability] = DEFAULT_CAPABILITIES,
        healthy: bool = True,
    ) -> None:
        self._channel = channel
        self._capabilities = capabilities
        self._healthy = healthy
        self.sent: list[SendRequest] = []
        self.edited: list[tuple[str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.fail_next_send: ChannelErrorCode | None = None
        self.answered: list[tuple[str, str]] = []
        """Every callback acknowledged, so a test can assert the owner's
        client was told something rather than left spinning."""

        self.fail_next_delete: ChannelErrorCode | None = None
        """Makes the vendor refuse one delete, which is how the recall
        path's edit fallback gets exercised without a network."""
        self._counter = 0

    @property
    def channel(self) -> ChannelName:
        return self._channel

    def capabilities(self) -> frozenset[ChannelCapability]:
        return self._capabilities

    def normalize_inbound(self, raw_payload: Mapping[str, Any]) -> Result[InboundMessage]:
        """Accepts its own minimal shape: thread_id, message_id, peer_id, text.

        Missing fields return MALFORMED_PAYLOAD rather than raising —
        matching a real adapter, since that is the contract a caller
        depends on when handling untrusted input.
        """
        required = ("thread_id", "message_id", "peer_id", "text")
        missing = [key for key in required if key not in raw_payload]
        if missing:
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message=f"Payload is missing: {', '.join(missing)}.",
            )
        return Ok(
            InboundMessage(
                channel=self._channel,
                external_thread_id=str(raw_payload["thread_id"]),
                external_message_id=str(raw_payload["message_id"]),
                peer_id=str(raw_payload["peer_id"]),
                text=str(raw_payload["text"]),
                received_at=datetime.now(UTC),
                peer_display_name=(
                    None
                    if raw_payload.get("peer_display_name") is None
                    else str(raw_payload["peer_display_name"])
                ),
                conversation_kind=ConversationKind(
                    raw_payload.get("conversation_kind", ConversationKind.DIRECT)
                ),
            )
        )

    async def send_message(self, request: SendRequest) -> Result[SendReceipt]:
        if self.fail_next_send is not None:
            code, self.fail_next_send = self.fail_next_send, None
            return ErrorResult(code=code, message="Fake adapter was told to fail this send.")
        self._counter += 1
        self.sent.append(request)
        return Ok(
            SendReceipt(
                channel=self._channel,
                external_thread_id=request.external_thread_id,
                external_message_id=f"fake-{self._counter}",
                idempotency_key=request.idempotency_key,
                sent_at=datetime.now(UTC),
            )
        )

    def normalize_callback(self, raw_payload: Mapping[str, Any]) -> Result[InboundCallback]:
        """Accepts its own minimal shape: callback_id, thread_id, action."""
        required = ("callback_id", "thread_id", "action")
        missing = [key for key in required if key not in raw_payload]
        if missing:
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message=f"Callback is missing: {', '.join(missing)}.",
            )
        return Ok(
            InboundCallback(
                channel=self._channel,
                callback_id=str(raw_payload["callback_id"]),
                external_thread_id=str(raw_payload["thread_id"]),
                peer_id=str(raw_payload.get("peer_id", raw_payload["thread_id"])),
                action=str(raw_payload["action"]),
                message_id=(
                    None
                    if raw_payload.get("message_id") is None
                    else str(raw_payload["message_id"])
                ),
            )
        )

    async def answer_callback(self, callback_id: str, text: str = "") -> Result[None]:
        self.answered.append((callback_id, text))
        return Ok(None)

    async def edit_message(
        self, external_thread_id: str, external_message_id: str, text: str
    ) -> Result[None]:
        self.edited.append((external_thread_id, external_message_id, text))
        return Ok(None)

    async def delete_message(
        self, external_thread_id: str, external_message_id: str
    ) -> Result[None]:
        if self.fail_next_delete is not None:
            code, self.fail_next_delete = self.fail_next_delete, None
            return ErrorResult(code=code, message="Fake adapter was told to fail this delete.")
        self.deleted.append((external_thread_id, external_message_id))
        return Ok(None)

    async def fetch_thread(self, thread_id: str, limit: int) -> Result[list[ChannelMessage]]:
        messages = [
            ChannelMessage(
                channel=self._channel,
                external_thread_id=thread_id,
                external_message_id=request.idempotency_key,
                direction=MessageDirection.OUTBOUND,
                text=request.text,
                created_at=datetime.now(UTC),
            )
            for request in self.sent
            if request.external_thread_id == thread_id
        ]
        return Ok(messages[-limit:])

    async def health_check(self) -> Result[HealthReport]:
        if not self._healthy:
            return ErrorResult(
                code=ChannelErrorCode.TRANSPORT_FAILURE,
                message="Fake adapter was constructed unhealthy.",
            )
        return Ok(HealthReport(status=HealthReport.HEALTHY, checks={"adapter": "fake"}))
