"""TelegramBotAdapter (COWORK_ZONE.md §4.2, §6.5, §14).

Driven through ``httpx.MockTransport`` — real client, real request
construction, real response parsing, no network. What is faked is
Telegram, which is the only part that cannot be run in a test.
"""

from __future__ import annotations

import httpx
from tests.fixtures.telegram_fixtures import (
    MESSAGE_UPDATE,
    NON_TEXT_UPDATE,
    edited_message_update,
)

from backend.core.interfaces import ChannelCapability, ChannelErrorCode, ChannelName
from backend.core.result import ErrorResult, Ok
from backend.managers.channels.adapters.telegram_bot_adapter import (
    TelegramBotAdapter,
    message_identity,
)
from backend.security.credentials import StaticCredentialResolver

TOKEN = "123456:SUPER-SECRET-BOT-TOKEN"


def _adapter(handler) -> TelegramBotAdapter:
    return TelegramBotAdapter(
        StaticCredentialResolver({"telegram_bot": TOKEN}),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _ok(result):
    return lambda request: httpx.Response(200, json={"ok": True, "result": result})


class TestCapabilities:
    def test_it_declares_only_what_the_send_path_can_honour(self) -> None:
        """§4.2's argument collapses if a capability can mean "the vendor
        could, in principle"."""
        declared = _adapter(_ok({})).capabilities()
        assert ChannelCapability.SEND_TEXT in declared
        assert ChannelCapability.SEND_MEDIA not in declared
        assert ChannelCapability.PUBLISH_REEL not in declared


class TestNormalization:
    def test_a_plain_message_becomes_the_internal_schema(self) -> None:
        normalized = _adapter(_ok({})).normalize_inbound(MESSAGE_UPDATE)
        assert isinstance(normalized, Ok)
        message = normalized.value
        assert message.channel is ChannelName.TELEGRAM
        assert message.external_thread_id == "5551212"
        assert message.peer_id == "9001"
        assert message.text == "hello there"
        assert message.peer_display_name == "@alex"

    def test_the_message_id_carries_its_chat(self) -> None:
        """Telegram's message_id is unique per chat, not per bot. A bare
        one would collide across chats and silently drop a real message
        as a duplicate against UNIQUE(channel, external_message_id)."""
        normalized = _adapter(_ok({})).normalize_inbound(MESSAGE_UPDATE)
        assert isinstance(normalized, Ok)
        assert normalized.value.external_message_id == "5551212:77"
        assert message_identity("5551212", 77) == "5551212:77"

    def test_a_non_text_message_is_rejected_rather_than_stored_empty(self) -> None:
        rejected = _adapter(_ok({})).normalize_inbound(NON_TEXT_UPDATE)
        assert isinstance(rejected, ErrorResult)
        assert rejected.code == ChannelErrorCode.MALFORMED_PAYLOAD

    def test_an_update_that_is_not_a_message_is_rejected_not_raised(self) -> None:
        """Edits and callback queries are normal traffic this phase has no
        handler for — expected, not a fault."""
        rejected = _adapter(_ok({})).normalize_inbound(edited_message_update())
        assert isinstance(rejected, ErrorResult)
        assert rejected.code == ChannelErrorCode.MALFORMED_PAYLOAD


class TestTheTokenNeverEscapes:
    """The Bot API puts the token in the URL path, and httpx puts request
    URLs into several of its exception messages. Both halves of that are
    outside our control; what is inside it is never interpolating an
    exception's text or a response URL into an error we return."""

    async def test_a_timeout_message_carries_no_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("timed out", request=request)

        result = await _adapter(handler).health_check()
        assert isinstance(result, Ok)  # health degrades rather than failing
        assert TOKEN not in str(result.value.checks)

    async def test_a_transport_error_message_carries_no_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        sent = await _adapter(handler).fetch_updates()
        assert isinstance(sent, ErrorResult)
        assert TOKEN not in sent.message
        assert "SUPER-SECRET" not in sent.message

    async def test_an_api_error_body_carries_no_token(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "chat not found"})

        result = await _adapter(handler).fetch_updates()
        assert isinstance(result, ErrorResult)
        assert TOKEN not in result.message
        assert "chat not found" in result.message

    async def test_the_request_actually_uses_the_token(self) -> None:
        """The redaction assertions above would pass trivially if the
        token were never used at all."""
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"ok": True, "result": []})

        await _adapter(handler).fetch_updates()
        assert seen == [f"/bot{TOKEN}/getUpdates"]


class TestErrorMapping:
    async def test_a_429_becomes_rate_limited(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"ok": False, "description": "Too Many Requests"})

        result = await _adapter(handler).fetch_updates()
        assert isinstance(result, ErrorResult)
        assert result.code == ChannelErrorCode.RATE_LIMITED

    async def test_a_401_names_the_credential_not_the_transport(self) -> None:
        """A revoked token and an unreachable API need different fixes,
        so they get different codes."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

        result = await _adapter(handler).fetch_updates()
        assert isinstance(result, ErrorResult)
        assert result.code == ChannelErrorCode.CREDENTIAL_UNAVAILABLE

    async def test_a_missing_credential_stops_before_any_request(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, json={"ok": True, "result": []})

        adapter = TelegramBotAdapter(
            StaticCredentialResolver({}),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        result = await adapter.fetch_updates()
        assert isinstance(result, ErrorResult)
        assert calls == []

    async def test_fetch_thread_says_it_cannot_rather_than_returning_empty(self) -> None:
        """A bot cannot read chat history; an empty list would look like
        an empty conversation."""
        result = await _adapter(_ok([])).fetch_thread("5551212", 10)
        assert isinstance(result, ErrorResult)
        assert result.code == ChannelErrorCode.CAPABILITY_UNSUPPORTED


class TestSendAndHealth:
    async def test_a_send_returns_a_receipt_with_the_composite_id(self) -> None:
        from backend.core.interfaces import SendRequest

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"ok": True, "result": {"message_id": 88, "date": 1_700_000_000}}
            )

        sent = await _adapter(handler).send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id="5551212",
                text="hi",
                idempotency_key="k1",
            )
        )
        assert isinstance(sent, Ok)
        assert sent.value.external_message_id == "5551212:88"
        assert sent.value.idempotency_key == "k1"

    async def test_health_reports_the_bot_identity(self) -> None:
        result = await _adapter(_ok({"username": "jarvis_bot"})).health_check()
        assert isinstance(result, Ok)
        assert result.value.status == result.value.HEALTHY
        assert result.value.checks["bot_username"] == "jarvis_bot"


class TestConversationKind:
    """§7.2 puts Telegram groups and channels at L0 while a direct chat
    with the same person may run far higher. Phase 1 normalized this
    away; without it that row of the table cannot be implemented."""

    def test_a_private_chat_is_direct(self) -> None:
        from backend.core.interfaces import ConversationKind

        normalized = _adapter(_ok({})).normalize_inbound(MESSAGE_UPDATE)
        assert isinstance(normalized, Ok)
        assert normalized.value.conversation_kind is ConversationKind.DIRECT

    def test_groups_supergroups_and_channels_are_all_group(self) -> None:
        from tests.fixtures.telegram_fixtures import message_update

        from backend.core.interfaces import ConversationKind

        for chat_type in ("group", "supergroup", "channel"):
            update = message_update(update_id=1, message_id=1)
            update["message"]["chat"]["type"] = chat_type
            normalized = _adapter(_ok({})).normalize_inbound(update)
            assert isinstance(normalized, Ok)
            assert normalized.value.conversation_kind is ConversationKind.GROUP, chat_type

    def test_an_unrecognised_chat_type_is_treated_as_a_group(self) -> None:
        """The failure that matters is a group governed as a private
        chat, not the reverse — so anything unfamiliar takes the
        restrictive branch."""
        from tests.fixtures.telegram_fixtures import message_update

        from backend.core.interfaces import ConversationKind

        update = message_update(update_id=1, message_id=1)
        update["message"]["chat"]["type"] = "something_telegram_added_later"
        normalized = _adapter(_ok({})).normalize_inbound(update)
        assert isinstance(normalized, Ok)
        assert normalized.value.conversation_kind is ConversationKind.GROUP


class TestEditAndDelete:
    """The two capabilities Phase 1 declared and did not implement
    (COWORK_ZONE.md §26.7). They exist now because the recall window
    needs them, and because a declared capability with no method behind
    it is exactly what §4.2's declaration rule exists to prevent."""

    async def test_delete_sends_the_vendors_own_message_id(self) -> None:
        """Our external id is "{chat}:{id}"; Telegram wants its half back."""
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            seen.append({"path": request.url.path, "body": json.loads(request.content)})
            return httpx.Response(200, json={"ok": True, "result": True})

        result = await _adapter(handler).delete_message("5551212", "5551212:88")

        assert isinstance(result, Ok)
        assert seen[0]["path"].endswith("/deleteMessage")
        assert seen[0]["body"] == {"chat_id": "5551212", "message_id": "88"}

    async def test_edit_sends_the_replacement_text(self) -> None:
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {}})

        result = await _adapter(handler).edit_message("5551212", "5551212:88", "withdrawn")

        assert isinstance(result, Ok)
        assert seen[0]["text"] == "withdrawn"
        assert seen[0]["message_id"] == "88"

    async def test_a_refused_delete_comes_back_as_a_typed_error(self) -> None:
        """Which is what lets the recall path fall back to an edit rather
        than reporting success for something that did not happen."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400, json={"ok": False, "description": "message can't be deleted"}
            )

        result = await _adapter(handler).delete_message("5551212", "5551212:88")

        assert isinstance(result, ErrorResult)
        assert result.code == ChannelErrorCode.TRANSPORT_FAILURE

    def test_both_capabilities_are_still_declared(self) -> None:
        declared = _adapter(_ok({})).capabilities()
        assert ChannelCapability.EDIT_MESSAGE in declared
        assert ChannelCapability.DELETE_MESSAGE in declared


class TestButtonsAndCallbacks:
    """The two Telegram primitives Phase 2c added."""

    async def test_buttons_become_an_inline_keyboard(self) -> None:
        import json

        from backend.core.interfaces import MessageButton, SendRequest

        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200, json={"ok": True, "result": {"message_id": 5, "date": 1_700_000_000}}
            )

        await _adapter(handler).send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id="5551212",
                text="decide",
                idempotency_key="k",
                buttons=(
                    MessageButton(label="✅ Yubor", action="ok:ABC123"),
                    MessageButton(label="🗑 Bekor", action="no:ABC123"),
                ),
            )
        )

        keyboard = seen[0]["reply_markup"]["inline_keyboard"]
        # One row: a phone buries the last of a vertical stack.
        assert len(keyboard) == 1
        assert [b["text"] for b in keyboard[0]] == ["✅ Yubor", "🗑 Bekor"]
        assert [b["callback_data"] for b in keyboard[0]] == ["ok:ABC123", "no:ABC123"]

    async def test_a_send_without_buttons_carries_no_markup(self) -> None:
        import json

        from backend.core.interfaces import SendRequest

        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200, json={"ok": True, "result": {"message_id": 5, "date": 1_700_000_000}}
            )

        await _adapter(handler).send_message(
            SendRequest(
                channel=ChannelName.TELEGRAM,
                external_thread_id="5551212",
                text="plain",
                idempotency_key="k",
            )
        )
        assert "reply_markup" not in seen[0]

    def test_a_callback_query_normalizes(self) -> None:
        update = {
            "callback_query": {
                "id": "9001",
                "from": {"id": 42},
                "data": "ok:ABC123",
                "message": {"message_id": 77, "chat": {"id": 5551212, "type": "private"}},
            }
        }
        normalized = _adapter(_ok({})).normalize_callback(update)
        assert isinstance(normalized, Ok)
        assert normalized.value.callback_id == "9001"
        assert normalized.value.action == "ok:ABC123"
        assert normalized.value.external_thread_id == "5551212"
        # Composite, like every other message id in this adapter.
        assert normalized.value.message_id == "5551212:77"

    def test_a_callback_without_a_chat_cannot_be_authorized(self) -> None:
        """No chat id means no way to apply §14's owner check, so it is
        refused rather than trusted."""
        rejected = _adapter(_ok({})).normalize_callback(
            {"callback_query": {"id": "1", "data": "ok:X"}}
        )
        assert isinstance(rejected, ErrorResult)
        assert rejected.code == ChannelErrorCode.MALFORMED_PAYLOAD

    def test_a_callback_without_data_is_not_ours(self) -> None:
        rejected = _adapter(_ok({})).normalize_callback(
            {"callback_query": {"id": "1", "message": {"chat": {"id": 1}}}}
        )
        assert isinstance(rejected, ErrorResult)

    async def test_answering_a_callback_hits_the_right_method(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.url.path)
            return httpx.Response(200, json={"ok": True, "result": True})

        result = await _adapter(handler).answer_callback("9001", "Sent.")
        assert isinstance(result, Ok)
        assert seen[0].endswith("/answerCallbackQuery")

    def test_reply_to_message_is_normalized(self) -> None:
        from tests.fixtures.telegram_fixtures import message_update

        update = message_update(update_id=1, message_id=90)
        update["message"]["reply_to_message"] = {"message_id": 77}
        normalized = _adapter(_ok({})).normalize_inbound(update)
        assert isinstance(normalized, Ok)
        assert normalized.value.reply_to_message_id == "5551212:77"

    def test_an_ordinary_message_replies_to_nothing(self) -> None:
        normalized = _adapter(_ok({})).normalize_inbound(MESSAGE_UPDATE)
        assert isinstance(normalized, Ok)
        assert normalized.value.reply_to_message_id is None
