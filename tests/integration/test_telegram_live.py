"""ONE integration test against the REAL Telegram Bot API.

COWORK_ZONE.md §18's Phase 1 exit criterion is a round trip "through
fakes and through one real channel at L0" — and a very convincing fake is
not a real channel. Everything else in the channel suite runs against
``FakeChannelAdapter`` or a mocked transport; this is the exception, and
it stays exactly one file on purpose.

Skipped automatically when no bot token is stored in the OS keychain,
which is the default in CI and on a fresh checkout. Same mechanism as
``test_gemini_live.py``: the marker alone skips nothing, so the skip is
gated on the credential actually being resolvable.

To run it for real:

    python scripts/setup/store_api_key.py telegram_bot
    export JARVIS_TELEGRAM_TEST_CHAT_ID=<your chat id>
    pytest tests/integration/test_telegram_live.py -m integration -v

The chat id is an environment variable rather than a stored secret
because it is not one — it is an identifier, the same kind of thing as
``owner_chat_id`` in config. Get it by messaging your bot once and
reading ``chat.id`` from ``getUpdates``, or from @userinfobot.

**What this test does to your account:** it sends one short message from
your bot to the chat you name. It reads nothing else and writes nothing
else.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from backend.core.interfaces import ChannelName, SendRequest, TaskStatus
from backend.core.result import ErrorResult, Ok
from backend.managers.channels.adapters.telegram_bot_adapter import (
    CREDENTIAL_NAME,
    TelegramBotAdapter,
)
from backend.managers.channels.channel_manager import ChannelManager
from backend.managers.channels.repositories import MessageRepository, ThreadRepository
from backend.managers.cowork.worker import ObserverAgent, ZoneWorker
from backend.security.credentials import KeychainCredentialResolver
from backend.security.secrets import MissingAPIKeyError, get_api_key
from backend.services.channel_inbound import ChannelInboundService, TelegramPollingLoop

pytestmark = pytest.mark.integration

CHAT_ID_ENV = "JARVIS_TELEGRAM_TEST_CHAT_ID"


def _has_bot_token() -> bool:
    try:
        get_api_key(CREDENTIAL_NAME)
    except MissingAPIKeyError:
        return False
    return True


def _chat_id() -> str | None:
    return os.environ.get(CHAT_ID_ENV)


@pytest.mark.skipif(
    not _has_bot_token(),
    reason=f"No '{CREDENTIAL_NAME}' token in the OS keychain.",
)
async def test_the_live_bot_is_reachable_and_declares_itself() -> None:
    """The cheapest half: no message sent, no chat id needed.

    Worth having separately — if this fails, the round-trip test below
    fails for a reason that has nothing to do with the channel layer.
    """
    adapter = TelegramBotAdapter(KeychainCredentialResolver())
    try:
        health = await adapter.health_check()
        assert isinstance(health, Ok)
        assert health.value.status == health.value.HEALTHY, health.value.checks
        assert health.value.checks["bot_username"]
    finally:
        await adapter.aclose()


@pytest.mark.skipif(
    not _has_bot_token() or _chat_id() is None,
    reason=f"Needs a stored '{CREDENTIAL_NAME}' token and ${CHAT_ID_ENV}.",
)
async def test_a_real_message_round_trips_to_a_completed_task_and_a_real_reply(
    tmp_path: Path,
) -> None:
    """§18's Phase 1 exit criterion, against the live Bot API.

    Sequence: poll for whatever the owner has sent the bot, ingest it,
    watch it become a completed board task, then send a real reply back
    through ChannelManager and confirm Telegram accepted it.

    **Requires that you have messaged the bot recently.** ``getUpdates``
    returns only what arrived while the bot was listening and has not yet
    been acknowledged — there is no history to fall back on, which is
    exactly why ``fetch_thread`` reports the Bot API cannot do it. If
    nothing is pending the test says so rather than passing vacuously.
    """
    from tests.fixtures.cowork_harness import build_zone_config, open_stack

    chat_id = _chat_id()
    assert chat_id is not None

    stack = await open_stack(tmp_path, config=build_zone_config(members=("ObserverAgent",)))
    adapter = TelegramBotAdapter(KeychainCredentialResolver())
    channels = ChannelManager(
        adapters=[adapter],
        threads=ThreadRepository(stack.db),
        messages=MessageRepository(stack.db),
        events=stack.bus,
    )
    loop = TelegramPollingLoop(
        adapter=adapter,
        service=ChannelInboundService(channels=channels, zone=stack.manager),
        poll_timeout=5,
    )
    worker = ZoneWorker(stack.manager, ObserverAgent(), poll_interval=0.1)
    try:
        await stack.manager.start()
        await worker.start()

        ingested = await loop.poll_once()
        if ingested == 0:
            pytest.skip(
                "No pending Telegram updates. Send your bot a text message, "
                "then re-run — getUpdates has no history to read."
            )

        # Inbound half: it reached the board and a real worker drained it.
        import asyncio

        event_loop = asyncio.get_running_loop()
        deadline = event_loop.time() + 15.0
        completed = 0
        while event_loop.time() < deadline:
            snapshot = await stack.board.snapshot(stack.manager.zone_id)
            completed = snapshot.depth(TaskStatus.COMPLETED)
            if completed >= 1:
                break
            await asyncio.sleep(0.1)
        assert completed >= 1, "inbound message never completed as a task"

        # Outbound half: a real send, through the real limiter and the
        # real idempotency reservation, to the real API.
        request = SendRequest(
            channel=ChannelName.TELEGRAM,
            external_thread_id=chat_id,
            text="J.A.R.V.I.S Cowork Zone Phase 1: channel round-trip verified.",
            idempotency_key=f"phase1-live-{chat_id}",
        )
        sent = await channels.send_message(request)
        assert isinstance(sent, Ok), (
            sent.message if isinstance(sent, ErrorResult) else "unreachable"
        )
        assert sent.value.external_message_id

        # And the idempotency guarantee holds against the real vendor: a
        # replayed send does not produce a second message in the chat.
        replayed = await channels.send_message(request)
        assert isinstance(replayed, Ok)
        assert replayed.value.deduplicated
        assert replayed.value.external_message_id == sent.value.external_message_id
    finally:
        await worker.stop()
        await adapter.aclose()
        await stack.close()


@pytest.mark.skipif(
    not _has_bot_token() or _chat_id() is None,
    reason=f"Needs a stored '{CREDENTIAL_NAME}' token and ${CHAT_ID_ENV}.",
)
async def test_a_real_message_is_sent_and_then_recalled_inside_the_window(
    tmp_path: Path,
) -> None:
    """§7.3 point 3's recall, against the live Bot API.

    **Why this test exists and the L3 agent path does not.** Everything
    between an inbound message and an autonomous send is proven against
    fakes, and re-proving it here would spend a real model call to
    re-check wiring the integration suite already covers. What the fakes
    *cannot* prove is the one assumption taken from Telegram's
    documentation rather than measured: that a bot may delete its own
    message inside a window far longer than the 90 seconds §7.3
    configures. If that is wrong, the recall window is decorative — so it
    is the half worth a real API call.

    Sequence: send with a recall window, withdraw it, confirm Telegram
    accepted the deletion, then confirm the second attempt is refused by
    *our* deadline rather than by theirs.

    **What this does to your account:** sends one short message to the
    chat you name and deletes it seconds later. Both may be briefly
    visible.
    """
    from datetime import UTC, datetime, timedelta

    from tests.fixtures.cowork_harness import build_zone_config, open_stack

    from backend.core.interfaces import ChannelErrorCode, SendRequest
    from backend.managers.channels.channel_manager import ChannelManager

    chat_id = _chat_id()
    assert chat_id is not None

    stack = await open_stack(tmp_path, config=build_zone_config())
    adapter = TelegramBotAdapter(KeychainCredentialResolver())
    channels = ChannelManager(
        adapters=[adapter],
        threads=ThreadRepository(stack.db),
        messages=MessageRepository(stack.db),
        events=stack.bus,
    )
    try:
        await stack.manager.start()
        # Outbound refuses a thread that has never received anything, so
        # the owner's own thread is seeded exactly as bootstrap does.
        await ThreadRepository(stack.db).ensure(
            zone_id=stack.manager.zone_id,
            channel=ChannelName.TELEGRAM,
            external_thread_id=chat_id,
            peer_id=chat_id,
            peer_display_name="owner",
        )

        sent = await channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=chat_id,
                text="Phase 2b: recall window check — this deletes itself in a moment.",
                idempotency_key=f"phase2b-recall-{chat_id}",
            ),
            recall_seconds=90,
        )
        assert isinstance(sent, Ok), (
            sent.message if isinstance(sent, ErrorResult) else "unreachable"
        )

        withdrawn = await channels.recall(
            ChannelName.TELEGRAM,
            sent.value.external_message_id,
            withdrawal_notice="(withdrawn)",
        )
        assert isinstance(withdrawn, Ok), (
            withdrawn.message if isinstance(withdrawn, ErrorResult) else "unreachable"
        )

        # Telegram accepted the delete. Now the half only our own code can
        # refuse: a second attempt, and an attempt past the deadline.
        again = await channels.recall(
            ChannelName.TELEGRAM,
            sent.value.external_message_id,
            withdrawal_notice="(withdrawn)",
        )
        assert isinstance(again, ErrorResult)
        assert again.code == ChannelErrorCode.RECALL_ALREADY_DONE

        second = await channels.send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id=chat_id,
                text="Phase 2b: window-expiry check — this one stays.",
                idempotency_key=f"phase2b-expired-{chat_id}",
            ),
            recall_seconds=90,
        )
        assert isinstance(second, Ok)
        too_late = await channels.recall(
            ChannelName.TELEGRAM,
            second.value.external_message_id,
            withdrawal_notice="(withdrawn)",
            at=datetime.now(UTC) + timedelta(seconds=91),
        )
        assert isinstance(too_late, ErrorResult)
        assert too_late.code == ChannelErrorCode.RECALL_WINDOW_CLOSED

        # And tidy up the one that stayed, proving in passing that
        # Telegram's own window is far wider than ours.
        cleanup = await adapter.delete_message(
            chat_id, second.value.external_message_id
        )
        assert isinstance(cleanup, Ok), "Telegram refused a delete well inside 48 hours"
    finally:
        await adapter.aclose()
        await stack.close()
