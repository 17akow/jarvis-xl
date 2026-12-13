"""The join between the channel layer and the Zone Board (§6.5).

§6.5 draws ``channel.message.received`` -> ``CoworkManager.submit_task``.
That arrow needs somewhere to live, and neither manager is the right
home: ChannelManager owning it would make the two managers mutually
dependent (§3.2 lists board work under none of its responsibilities), and
CoworkManager owning it would put channel knowledge in the component §21.2
insists does no domain reasoning. So it is a service — which is what
SYSTEM_DESIGN.md §18 says a service is for: orchestrating managers that
should not know about each other.

**Why a direct call rather than an event subscriber.** The arrow *is* an
event in the diagram, and a subscriber would be the looser coupling. It
would also be wrong here: channel events deliberately carry no message
body (§9), so a subscriber would have to re-read the row it was just told
about, and — worse — a failure to submit the task would be invisible to
whoever delivered the message, leaving the vendor's update acknowledged
and the work silently dropped. Calling directly keeps delivery and
submission in one outcome the poller can act on.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from backend.core.interfaces import (
    ChannelName,
    CoworkErrorCode,
    CoworkTask,
    IChannelAdapter,
    TaskPriority,
    TaskSubmission,
    TaskType,
)
from backend.core.result import ErrorResult, Ok, Result
from backend.managers.channels.adapters.telegram_bot_adapter import TelegramBotAdapter
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.cowork.cowork_manager import CoworkManager
from backend.services.control_commands import ControlCommandService, owner_reply

logger = logging.getLogger(__name__)


class ChannelInboundService:
    """Records one inbound message and puts the work on the board."""

    def __init__(
        self,
        *,
        channels: ChannelManager,
        zone: CoworkManager,
        task_type: TaskType = TaskType.CHANNEL_INBOUND_OBSERVE,
        commands: ControlCommandService | None = None,
    ) -> None:
        self._channels = channels
        self._zone = zone
        self._commands = commands
        """The control plane, when one is wired.

        Commands are intercepted here rather than handled by an agent,
        and the reason is not tidiness: a ``/kill`` that became a board
        task would wait behind the queue it is trying to stop, and a
        ``/pause`` submitted to a paused zone would never be claimed at
        all. The control plane has to work when the thing it controls
        does not.

        It also keeps the owner's own chat out of the reply path
        entirely — otherwise the agent would draft a friendly answer to
        ``/status``."""
        self._task_type = task_type
        """Which task an inbound message becomes, injected rather than
        derived from the channel.

        The temptation is to map channel -> task type here, and it would
        work today because there is one channel. It would also put a
        routing decision in the component that exists to *avoid* the two
        managers knowing about each other, and it would make the observe
        path unreachable the moment a real agent exists. The composition
        root knows which agents are wired; it says which task to raise."""

    async def ingest(
        self, channel: ChannelName, raw_payload: Mapping[str, Any]
    ) -> Result[CoworkTask | None]:
        """Normalize, record, and submit.

        Returns ``Ok(None)`` for a redelivery — nothing new happened, and
        the caller should treat that as success so it stops retrying.

        Two independent dedupe gates run here and both are load-bearing.
        ``receive`` collapses duplicate *history* on the vendor's message
        id; ``submit_task`` collapses duplicate *work* on the same id
        (§5.2). Either alone would leave a hole: without the first, a
        replayed update writes a second row; without the second, a
        message recorded but not yet submitted could be submitted twice.
        """
        zone_id = self._zone.zone_id
        if zone_id is None:
            return ErrorResult(
                code=CoworkErrorCode.ZONE_NOT_FOUND,
                message="Zone has no id yet; inbound cannot be routed before initialize().",
            )

        received = await self._channels.receive(
            zone_id=zone_id, channel=channel, raw_payload=raw_payload
        )
        if isinstance(received, ErrorResult):
            return received
        message = received.value
        if message.is_duplicate:
            return Ok(None)

        inbound = message.inbound

        # The control plane, before the board. Recorded first (above) so
        # the command still appears in the thread history — an audit that
        # cannot show the owner typing /kill is missing the row that
        # matters most.
        if self._commands is not None and self._commands.looks_like_a_command(
            inbound.external_thread_id, inbound.text
        ):
            answer = await self._commands.handle(
                inbound.text, correlation_id=message.correlation_id
            )
            await self._channels.send_message(
                owner_reply(
                    answer,
                    correlation_id=message.correlation_id,
                    owner_chat_id=inbound.external_thread_id,
                )
            )
            return Ok(None)

        # A reply to a draft card resolves that draft, whatever the
        # text says. Checked before the owner-thread rule below, because
        # a reply IS the owner acting on a draft rather than talking to
        # themselves — and before the board, for the same reason
        # commands are: it is a decision, not work.
        if (
            self._commands is not None
            and inbound.reply_to_message_id is not None
            and self._commands.is_owner(inbound.external_thread_id)
        ):
            target = await self._commands.pending_for_card(inbound.reply_to_message_id)
            if target is not None:
                answer = await self._commands.handle_reply(target, inbound.text)
                await self._channels.send_message(
                    owner_reply(
                        answer,
                        correlation_id=message.correlation_id,
                        owner_chat_id=inbound.external_thread_id,
                    )
                )
                return Ok(None)

        task_type = self._task_type
        if self._commands is not None and self._commands.is_owner(
            inbound.external_thread_id
        ):
            # The owner's chat is the control plane (§6.5), not a
            # conversation the agent replies to. Anything the owner types
            # that is not a command is recorded and observed — never
            # drafted.
            #
            # This is not tidiness. That thread carries command traffic:
            # the owner's /start and the help text answering it are
            # stored messages like any other, and Phase 2b feeds thread
            # history into the draft prompt. The first real draft
            # generated from it opened with "It looks like you might have
            # pasted a list of commands by mistake" — the model read the
            # help text as something the owner had said and answered it.
            # It also compounds: every draft card delivered to the owner
            # becomes history for the next one.
            #
            # Recording commands and then drafting from them were two
            # correct decisions that were wrong together.
            task_type = TaskType.CHANNEL_INBOUND_OBSERVE
            logger.info(
                "owner message observed, not drafted",
                extra={
                    "event": "ChannelOwnerMessageObserved",
                    "thread_id": message.thread.id,
                },
            )
        submitted = await self._zone.submit_task(
            TaskSubmission(
                task_type=task_type,
                # Ids only. The body stays in channel_messages: task
                # payloads are rendered by the UI board and travel in task
                # events, and neither is a place for a peer's private
                # message (§9, §14).
                payload={
                    "channel": str(channel),
                    "thread_id": message.thread.id,
                    "external_thread_id": inbound.external_thread_id,
                    "external_message_id": inbound.external_message_id,
                    "peer_id": inbound.peer_id,
                    # Carried on the task rather than read back from the
                    # thread, because channel_threads has no column for
                    # it and adding one would persist a fact that only
                    # matters at the moment a policy is evaluated.
                    "conversation_kind": str(inbound.conversation_kind),
                },
                # §12's backpressure sheds scheduled content work
                # before conversations — "conversations degrade last" —
                # and priority is how the board knows which is which.
                priority=TaskPriority.HIGH,
                dedupe_key=inbound.external_message_id,
                correlation_id=message.correlation_id,
            )
        )
        if isinstance(submitted, ErrorResult):
            return submitted
        return Ok(submitted.value)


    async def ingest_callback(
        self, adapter: IChannelAdapter, raw_payload: Mapping[str, Any]
    ) -> None:
        """Resolve one button tap and acknowledge it.

        Always acknowledges, including on refusal and on a malformed
        payload — Telegram shows a spinner until something answers, and
        an owner staring at a stuck button learns nothing about why.
        """
        if self._commands is None:
            return
        normalized = adapter.normalize_callback(raw_payload)
        if isinstance(normalized, ErrorResult):
            logger.info(
                "callback payload rejected",
                extra={"event": "ChannelCallbackRejected", "code": str(normalized.code)},
            )
            return
        callback = normalized.value
        answer = await self._commands.handle_callback(callback)
        await adapter.answer_callback(callback.callback_id, answer)


class TelegramPollingLoop:
    """Drives ``getUpdates`` and feeds each update to the service.

    Telegram-specific by nature — long polling is a transport choice, not
    a general one — so it is named for Telegram rather than dressed up as
    a generic runner.

    **Offset is the acknowledgement.** Telegram redelivers every update
    until one is requested with a higher ``offset``, so the offset only
    advances after ``ingest`` returns a success. A crash mid-batch
    therefore redelivers, which is exactly the case the two dedupe gates
    exist for: at-least-once delivery, exactly-once effect.
    """

    def __init__(
        self,
        *,
        adapter: TelegramBotAdapter,
        service: ChannelInboundService,
        poll_timeout: int = 25,
        error_backoff_seconds: float = 5.0,
    ) -> None:
        self._adapter = adapter
        self._service = service
        self._poll_timeout = poll_timeout
        self._error_backoff = error_backoff_seconds
        self._offset: int | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="telegram-polling")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None

    async def poll_once(self) -> int:
        """One poll cycle. Returns how many updates produced new work.

        A redelivery counts as zero, not one. Telegram replays every
        update until a higher offset is requested, so counting replays
        would make the number describe the vendor's retry behaviour
        rather than what this system did with it.

        Public and separately callable so a test can drive exactly one
        cycle instead of racing a background loop.
        """
        updates = await self._adapter.fetch_updates(
            offset=self._offset, timeout=self._poll_timeout
        )
        if isinstance(updates, ErrorResult):
            logger.warning(
                "telegram poll failed",
                extra={"event": "TelegramPollFailed", "code": str(updates.code)},
            )
            return 0

        ingested = 0
        for update in updates.value:
            update_id = update.get("update_id")
            if "callback_query" in update:
                # A tap takes the second inbound path. It is not a
                # message: nothing to record, nothing to draft, and it
                # must be acknowledged or the owner's client shows an
                # error.
                await self._service.ingest_callback(self._adapter, update)
                if isinstance(update_id, int):
                    self._offset = update_id + 1
                continue
            outcome = await self._service.ingest(ChannelName.TELEGRAM, update)
            if isinstance(outcome, ErrorResult):
                # A payload this phase cannot handle (an edit, a sticker,
                # a join notice) is normal traffic, not a fault: the
                # offset still advances, or the loop would wedge on it
                # forever. A genuine failure is logged with its code so
                # the difference is visible.
                logger.info(
                    "inbound update not ingested",
                    extra={
                        "event": "TelegramUpdateSkipped",
                        "code": str(outcome.code),
                        "update_id": update_id,
                    },
                )
            elif outcome.value is not None:
                ingested += 1
            if isinstance(update_id, int):
                self._offset = update_id + 1
        return ingested

    async def _run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # The loop outlives any single failure. Backing off keeps
                # a persistent fault from becoming a hot loop against
                # Telegram, which is how a bot earns a rate-limit ban.
                logger.exception(
                    "telegram polling loop error", extra={"event": "TelegramPollLoopError"}
                )
                await asyncio.sleep(self._error_backoff)
