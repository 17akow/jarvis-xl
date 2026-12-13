"""ChannelManager — the external surface domain (COWORK_ZONE.md §3.2).

The only component permitted to talk to Telegram or an inbox vendor, and
the place where the four guarantees §3.2 lists actually live: adapter
resolution, normalization, idempotency in both directions, and outbound
rate limiting.

**Zero AI, zero autonomy** (§3.2's non-responsibilities, PROJECT_RULES
§8). This manager decides *whether a send is permitted mechanically* —
does the adapter support it, has the key been used, is there a token —
and never *what to say* or *whether to say it*. Those are the agent's and
the policy service's, and neither exists yet. If a model call ever
appears in this file, something has been put in the wrong layer.

**What it deliberately does not do: submit tasks.** §6.5 draws
``channel.message.received`` -> ``CoworkManager.submit_task``, but that
arrow is a subscriber, not a call. A ChannelManager that knew about the
board would make the two managers mutually dependent, and §3.2 lists
board work under neither. ``backend/services/channel_inbound.py`` owns
the join.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from backend.core.interfaces import (
    ChannelCapability,
    ChannelErrorCode,
    ChannelMessage,
    ChannelName,
    HealthReport,
    IChannelAdapter,
    IEventBus,
    SendReceipt,
    SendRequest,
)
from backend.core.result import ErrorResult, Ok, Result
from backend.events.types import CHANNEL_SOURCE, ChannelEvent, make_event
from backend.managers.channels.models import (
    ChannelMessageRow,
    ChannelThread,
    ReceivedMessage,
    ThreadState,
)
from backend.managers.channels.rate_limit import TokenBucket
from backend.managers.channels.repositories import MessageRepository, ThreadRepository

logger = logging.getLogger(__name__)


def correlation_for(channel: ChannelName, external_message_id: str) -> str:
    """The correlation id for everything caused by one inbound message.

    Deterministic rather than generated, so two managers that do not know
    each other — this one and the board — can arrive at the same value
    from the same message without threading an id between them. §13
    requires that a correlation id reconstruct the whole chain; derivation
    is what makes that survive a redelivery, a restart, and a task retried
    an hour later.
    """
    return f"{channel}:{external_message_id}"


class ChannelManager:
    """Resolves adapters, normalizes, deduplicates, and paces outbound."""

    def __init__(
        self,
        *,
        adapters: Sequence[IChannelAdapter],
        threads: ThreadRepository,
        messages: MessageRepository,
        events: IEventBus,
        limiters: Mapping[ChannelName, TokenBucket] | None = None,
    ) -> None:
        self._adapters: dict[ChannelName, IChannelAdapter] = {
            adapter.channel: adapter for adapter in adapters
        }
        self._threads = threads
        self._messages = messages
        self._events = events
        self._limiters = dict(limiters or {})

    # ------------------------------------------------------------------
    # Capability — answerable without I/O, because §4.2 requires it be
    # checkable "at plan time".
    # ------------------------------------------------------------------

    @property
    def channels(self) -> tuple[ChannelName, ...]:
        return tuple(self._adapters)

    def adapter_for(self, channel: ChannelName) -> Result[IChannelAdapter]:
        adapter = self._adapters.get(channel)
        if adapter is None:
            return ErrorResult(
                code=ChannelErrorCode.UNKNOWN_CHANNEL,
                message=f"No adapter registered for channel '{channel}'.",
            )
        return Ok(adapter)

    def capabilities(self, channel: ChannelName) -> Result[frozenset[ChannelCapability]]:
        adapter = self.adapter_for(channel)
        if isinstance(adapter, ErrorResult):
            return adapter
        return Ok(adapter.value.capabilities())

    def require_capability(
        self, channel: ChannelName, capability: ChannelCapability
    ) -> Result[None]:
        """§4.2's "missing capability is a typed error at plan time".

        Public and synchronous so an agent can ask before committing to a
        plan. The send path calls it too — a check an agent can skip is
        not a guarantee — but the answer is the same typed
        ``ErrorResult``, never an HTTP status.
        """
        declared = self.capabilities(channel)
        if isinstance(declared, ErrorResult):
            return declared
        if capability not in declared.value:
            return ErrorResult(
                code=ChannelErrorCode.CAPABILITY_UNSUPPORTED,
                message=(
                    f"Channel '{channel}' does not support {capability}. "
                    f"Declared: {', '.join(sorted(declared.value)) or 'none'}."
                ),
            )
        return Ok(None)

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    async def receive(
        self, *, zone_id: str, channel: ChannelName, raw_payload: Mapping[str, Any]
    ) -> Result[ReceivedMessage]:
        """Normalize one vendor payload and record it exactly once.

        A redelivery returns ``Ok`` with ``is_duplicate=True`` and
        publishes nothing. Publishing again would mean a subscriber that
        submits work sees two occurrences of one message — and the board's
        own dedupe would then be the only thing preventing a double reply,
        rather than the second of two independent gates.
        """
        adapter = self.adapter_for(channel)
        if isinstance(adapter, ErrorResult):
            return adapter

        normalized = adapter.value.normalize_inbound(raw_payload)
        if isinstance(normalized, ErrorResult):
            # Inbound is attacker-controllable (§14): a payload we cannot
            # parse is an expected event, logged and returned, never
            # raised. The payload itself is not logged.
            logger.info(
                "inbound payload rejected by normalization",
                extra={"event": "ChannelInboundRejected", "channel": channel},
            )
            return normalized
        inbound = normalized.value
        correlation_id = correlation_for(channel, inbound.external_message_id)

        thread = await self._threads.ensure(
            zone_id=zone_id,
            channel=channel,
            external_thread_id=inbound.external_thread_id,
            peer_id=inbound.peer_id,
            peer_display_name=inbound.peer_display_name,
        )
        _, created = await self._messages.record_inbound(
            thread_id=thread.id,
            external_thread_id=inbound.external_thread_id,
            channel=channel,
            external_message_id=inbound.external_message_id,
            body=inbound.text,
            correlation_id=correlation_id,
            media=inbound.media,
        )
        if not created:
            logger.info(
                "inbound message already recorded",
                extra={
                    "event": "ChannelInboundDuplicate",
                    "channel": channel,
                    "external_message_id": inbound.external_message_id,
                },
            )
            return Ok(
                ReceivedMessage(
                    inbound=inbound,
                    thread=thread,
                    is_duplicate=True,
                    correlation_id=correlation_id,
                )
            )

        await self._threads.touch_inbound(thread.id, inbound.received_at)
        await self._publish(
            ChannelEvent.MESSAGE_RECEIVED,
            correlation_id=correlation_id,
            payload={
                "channel": str(channel),
                "thread_id": thread.id,
                "external_thread_id": inbound.external_thread_id,
                "external_message_id": inbound.external_message_id,
                "peer_id": inbound.peer_id,
            },
        )
        return Ok(
            ReceivedMessage(
                inbound=inbound,
                thread=thread,
                is_duplicate=False,
                correlation_id=correlation_id,
            )
        )

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def send_message(
        self, request: SendRequest, *, recall_seconds: int = 0
    ) -> Result[SendReceipt]:
        """Send one message, at most once, no faster than the limiter allows.

        Order is deliberate: capability, then thread, then the
        idempotency reservation, then the rate-limit wait, then the
        vendor. Reserving before waiting means a duplicate is caught
        immediately instead of after sitting in a queue — and a caller
        retrying a send that already went out gets its answer without
        consuming a token it does not need.

        ``recall_seconds`` opens §7.3 point 3's window. Zero — the
        default — means the message was never recallable, which the
        recall path treats as a different state from a window that has
        closed. Only an autonomous send passes a non-zero value: a draft
        the owner approved does not need undoing, because they already
        read it.
        """
        permitted = self.require_capability(request.channel, ChannelCapability.SEND_TEXT)
        if isinstance(permitted, ErrorResult):
            return permitted
        adapter = self._adapters[request.channel]
        correlation_id = request.correlation_id or request.idempotency_key

        thread = await self._threads.get(request.channel, request.external_thread_id)
        if thread is None:
            # This phase replies; it does not open conversations. A send
            # into a thread nothing has ever received from is a bug in the
            # caller, and inventing the thread here would hide it.
            return ErrorResult(
                code=ChannelErrorCode.THREAD_NOT_FOUND,
                message=(
                    f"No known thread {request.external_thread_id} on "
                    f"'{request.channel}'. Outbound requires a thread that "
                    "has received at least one message."
                ),
            )
        if thread.state is ThreadState.MUTED:
            return ErrorResult(
                code=ChannelErrorCode.CAPABILITY_UNSUPPORTED,
                message=f"Thread {thread.id} is muted; no outbound permitted.",
            )

        message_id, existing = await self._messages.reserve_outbound(
            thread_id=thread.id,
            external_thread_id=request.external_thread_id,
            channel=request.channel,
            body=request.text,
            idempotency_key=request.idempotency_key,
            correlation_id=correlation_id,
        )
        if message_id is None and existing is not None:
            # §3.2: "duplicates are dropped, not resent." The caller sees
            # success — that is what makes a retry safe — and
            # ``deduplicated`` keeps the distinction observable.
            logger.info(
                "outbound suppressed as a duplicate",
                extra={
                    "event": "ChannelSendDeduplicated",
                    "channel": str(request.channel),
                    "idempotency_key": request.idempotency_key,
                },
            )
            return Ok(
                SendReceipt(
                    channel=request.channel,
                    external_thread_id=request.external_thread_id,
                    external_message_id=existing.external_message_id,
                    idempotency_key=request.idempotency_key,
                    sent_at=existing.created_at,
                    deduplicated=True,
                )
            )
        if message_id is None:  # pragma: no cover - reserve returns one or the other
            raise RuntimeError("reservation returned neither a key nor an existing message")

        waited = await self._acquire(request.channel)
        if waited > 0:
            await self._publish(
                ChannelEvent.RATE_LIMITED,
                correlation_id=correlation_id,
                payload={
                    "channel": str(request.channel),
                    "thread_id": thread.id,
                    "waited_seconds": round(waited, 3),
                },
            )

        sent = await adapter.send_message(request)
        if isinstance(sent, ErrorResult):
            # Free the key so a retry can take it. Leaving the reservation
            # would turn one transient network error into a permanently
            # unsendable message.
            await self._messages.release_reservation(message_id)
            await self._publish(
                ChannelEvent.SEND_FAILED,
                correlation_id=correlation_id,
                payload={
                    "channel": str(request.channel),
                    "thread_id": thread.id,
                    "idempotency_key": request.idempotency_key,
                    "code": str(sent.code),
                },
            )
            return sent

        receipt = sent.value
        recallable_until = (
            receipt.sent_at + timedelta(seconds=recall_seconds) if recall_seconds > 0 else None
        )
        await self._messages.confirm_outbound(
            message_id, receipt.external_message_id, recallable_until=recallable_until
        )
        await self._threads.touch_outbound(thread.id, receipt.sent_at)
        await self._publish(
            ChannelEvent.MESSAGE_SENT,
            correlation_id=correlation_id,
            payload={
                "channel": str(request.channel),
                "thread_id": thread.id,
                "external_thread_id": request.external_thread_id,
                "external_message_id": receipt.external_message_id,
                "idempotency_key": request.idempotency_key,
                "recallable_until": (
                    recallable_until.isoformat() if recallable_until else None
                ),
            },
        )
        return Ok(receipt)

    # ------------------------------------------------------------------
    # Reads and health
    # ------------------------------------------------------------------

    async def fetch_thread(
        self, channel: ChannelName, external_thread_id: str, *, limit: int = 50
    ) -> Result[list[ChannelMessage]]:
        """Recent history, read from our own rows rather than the vendor.

        The stored history is the one that survives a vendor outage, costs
        no rate-limit token, and matches what this system actually said —
        which is what an agent building context needs. ``IChannelAdapter``
        still declares ``fetch_thread`` because backfilling a thread this
        system did not observe is a real need; it is simply not this
        method.
        """
        permitted = self.require_capability(channel, ChannelCapability.READ_THREAD)
        if isinstance(permitted, ErrorResult):
            return permitted
        thread = await self._threads.get(channel, external_thread_id)
        if thread is None:
            return ErrorResult(
                code=ChannelErrorCode.THREAD_NOT_FOUND,
                message=f"No known thread {external_thread_id} on '{channel}'.",
            )
        stored = await self._messages.list_thread(
            thread.id, external_thread_id=external_thread_id, limit=limit
        )
        return Ok(list(stored))

    async def recall(
        self,
        channel: ChannelName,
        external_message_id: str,
        *,
        withdrawal_notice: str,
        at: datetime | None = None,
    ) -> Result[ChannelMessageRow]:
        """Withdraw a message that is still inside its recall window.

        **The deadline is checked here, before the vendor is called.**
        Leaving it to Telegram would mean the window's real length is
        whatever Telegram happens to allow (48 hours for a bot's own
        message) rather than what §7.3 point 3 configured — which would
        turn a 90-second safety envelope into a two-day one nobody chose.

        Delete first, edit as the fallback: a removed message leaves no
        trace, an annotated one leaves a visible correction, and a
        message that stays as written is the outcome recall exists to
        prevent. A vendor that refuses both is reported as a failure
        rather than recorded as a withdrawal.
        """
        now = at or datetime.now(UTC)
        message = await self._messages.get_by_external_id(channel, external_message_id)
        if message is None:
            return ErrorResult(
                code=ChannelErrorCode.THREAD_NOT_FOUND,
                message=f"No sent message {external_message_id} on '{channel}'.",
            )
        if message.recalled_at is not None:
            return ErrorResult(
                code=ChannelErrorCode.RECALL_ALREADY_DONE,
                message=f"That message was already withdrawn at {message.recalled_at}.",
            )
        if message.recallable_until is None:
            return ErrorResult(
                code=ChannelErrorCode.RECALL_NOT_AVAILABLE,
                message="That message was not sent autonomously; there is no undo for it.",
            )
        if now >= message.recallable_until:
            return ErrorResult(
                code=ChannelErrorCode.RECALL_WINDOW_CLOSED,
                message=(
                    "The recall window closed at "
                    f"{message.recallable_until.isoformat()}."
                ),
            )

        thread = await self._threads.get_by_id(message.thread_id)
        if thread is None:  # pragma: no cover - a message implies its thread
            return ErrorResult(
                code=ChannelErrorCode.THREAD_NOT_FOUND,
                message="The message's thread is missing.",
            )
        adapter = self.adapter_for(channel)
        if isinstance(adapter, ErrorResult):
            return adapter

        outcome = await self._withdraw(
            adapter.value, thread.external_thread_id, external_message_id, withdrawal_notice
        )
        if isinstance(outcome, ErrorResult):
            return outcome

        if not await self._messages.mark_recalled(message.id, at=now):
            # Someone else won the race between the vendor call and this
            # write. The message is gone either way; saying so twice is
            # what we avoid.
            return ErrorResult(
                code=ChannelErrorCode.RECALL_ALREADY_DONE,
                message="That message was already withdrawn.",
            )

        await self._publish(
            ChannelEvent.MESSAGE_RECALLED,
            correlation_id=message.correlation_id,
            payload={
                "channel": str(channel),
                "thread_id": message.thread_id,
                "external_message_id": external_message_id,
                "method": outcome.value,
            },
        )
        return Ok(message)

    async def recallable(
        self, channel: ChannelName, *, at: datetime | None = None, limit: int = 20
    ) -> tuple[ChannelMessageRow, ...]:
        """What is still undoable right now, newest first."""
        return await self._messages.list_recallable(
            channel, now=at or datetime.now(UTC), limit=limit
        )

    async def _withdraw(
        self,
        adapter: IChannelAdapter,
        external_thread_id: str,
        external_message_id: str,
        notice: str,
    ) -> Result[str]:
        """Delete, then edit. Returns which one worked."""
        if ChannelCapability.DELETE_MESSAGE in adapter.capabilities():
            deleted = await adapter.delete_message(external_thread_id, external_message_id)
            if not isinstance(deleted, ErrorResult):
                return Ok("deleted")
            logger.info(
                "delete refused; falling back to an edit",
                extra={"event": "ChannelRecallDeleteRefused", "code": str(deleted.code)},
            )
        if ChannelCapability.EDIT_MESSAGE in adapter.capabilities():
            edited = await adapter.edit_message(
                external_thread_id, external_message_id, notice
            )
            if not isinstance(edited, ErrorResult):
                return Ok("edited")
            return edited
        return ErrorResult(
            code=ChannelErrorCode.CAPABILITY_UNSUPPORTED,
            message=f"Channel '{adapter.channel}' can neither delete nor edit a message.",
        )

    async def thread(
        self, channel: ChannelName, external_thread_id: str
    ) -> ChannelThread | None:
        """The stored thread, or ``None`` if this peer has never written.

        Read-only, and public because a caller composing a message for the
        owner needs the peer's display name — reaching into the repository
        for it would put channel storage back in front of a caller the
        manager exists to shield from it.
        """
        return await self._threads.get(channel, external_thread_id)

    async def thread_by_id(self, thread_id: str) -> ChannelThread | None:
        """The stored thread by its internal id.

        Needed because a pending approval references the thread it came
        from by primary key, while sending needs the vendor's id. The
        alternative was storing the vendor id on the approval row, which
        would duplicate a fact that already has an owner.
        """
        return await self._threads.get_by_id(thread_id)

    async def health(self) -> dict[ChannelName, HealthReport]:
        """Per-adapter health (§13). Never raises — a health endpoint that
        fails when a dependency is unhealthy reports nothing about the
        others."""
        reports: dict[ChannelName, HealthReport] = {}
        for channel, adapter in self._adapters.items():
            try:
                probed = await adapter.health_check()
            except Exception as exc:  # pragma: no cover - defensive
                reports[channel] = HealthReport(
                    status=HealthReport.UNHEALTHY,
                    checks={"error": type(exc).__name__},
                )
                continue
            reports[channel] = (
                probed.value
                if isinstance(probed, Ok)
                else HealthReport(
                    status=HealthReport.UNHEALTHY,
                    checks={"code": str(probed.code), "reason": probed.message},
                )
            )
        return reports

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _acquire(self, channel: ChannelName) -> float:
        limiter = self._limiters.get(channel)
        return 0.0 if limiter is None else await limiter.acquire()

    async def _publish(
        self,
        event_type: ChannelEvent,
        *,
        correlation_id: str,
        payload: Mapping[str, Any],
    ) -> None:
        await self._events.publish(
            make_event(
                event_type,
                source=CHANNEL_SOURCE,
                payload=payload,
                correlation_id=correlation_id,
            )
        )
