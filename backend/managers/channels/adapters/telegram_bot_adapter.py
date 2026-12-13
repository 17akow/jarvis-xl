"""Telegram Bot API transport (COWORK_ZONE.md §4.2, §6.5).

**Long polling, not a webhook — a stated deviation from §6.5.** §6.5
opens "Telegram webhook -> ChannelManager.normalize_inbound". A webhook
needs a public HTTPS endpoint Telegram can reach. This is a local-first
single-user desktop application: there is no public endpoint, no reverse
proxy, and ``docker-compose.yml`` is an empty placeholder with every
service commented out. So inbound arrives via ``getUpdates`` long
polling, which needs nothing but an outbound connection.

The deviation is contained on purpose. ``normalize_inbound`` takes a
Telegram ``Update`` object, not an HTTP request, so adding a webhook
receiver later is a new *entry point* that hands the same object to the
same normalizer — not a change to this class.

**Bot API, not MTProto.** §20's open decision 3 weighs a bot against
automating the owner's real account. Only the Bot API is compatible with
SECURITY.md; a userbot violates Telegram's terms and risks a permanent
ban. That decision is not this module's to reopen.

**The token is in the URL path**, which is the Bot API's design and a
hazard here: ``https://api.telegram.org/bot<TOKEN>/sendMessage``. httpx
puts the request URL into several of its exception messages, so this
module never interpolates an exception's text or a response URL into an
``ErrorResult`` — only the exception class name and the HTTP status. The
token is also registered for log redaction when it is resolved, so the
two protections are independent.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from backend.core.interfaces import (
    ChannelCapability,
    ChannelErrorCode,
    ChannelMessage,
    ChannelName,
    ConversationKind,
    HealthReport,
    IChannelAdapter,
    ICredentialResolver,
    InboundCallback,
    InboundMessage,
    SendReceipt,
    SendRequest,
)
from backend.core.result import ErrorResult, Ok, Result

logger = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org"
CREDENTIAL_NAME = "telegram_bot"
"""What the resolver is asked for, and therefore what
``scripts/setup/store_api_key.py telegram_bot`` stores."""

REQUEST_TIMEOUT_SECONDS = 15.0
POLL_TIMEOUT_SECONDS = 25
"""Server-side long-poll hold. The HTTP timeout must exceed it, or every
idle poll would look like a network failure."""

CAPABILITIES = frozenset(
    {
        ChannelCapability.SEND_TEXT,
        ChannelCapability.READ_THREAD,
        ChannelCapability.EDIT_MESSAGE,
        ChannelCapability.DELETE_MESSAGE,
        ChannelCapability.INLINE_BUTTONS,
    }
)
"""No SEND_MEDIA. The Bot API supports it; this send path does not, and
§4.2's whole argument for capability declaration collapses if a
capability can mean "the vendor could, in principle". INLINE_BUTTONS is
declared because both halves exist — the keyboard on the way out and
``answerCallbackQuery`` on the way back."""


def message_identity(chat_id: Any, message_id: Any) -> str:
    """The globally-unique id for one Telegram message.

    Telegram's ``message_id`` is unique per chat, not per bot, so two
    chats routinely produce message 1. ``channel_messages`` constrains
    uniqueness on ``(channel, external_message_id)`` — a bare message_id
    would collide across chats and silently drop a real message as a
    duplicate. The chat id is therefore part of the identity.

    §6.5 suggests ``dedupe_key=update_id`` instead. ``update_id``
    identifies a *delivery*; this identifies a *message*, which is
    strictly stronger: it also collapses the same message redelivered
    under a fresh update_id, which is exactly what happens when an
    acknowledgement is lost.
    """
    return f"{chat_id}:{message_id}"


class TelegramBotAdapter(IChannelAdapter):
    """Transport for one Telegram bot."""

    def __init__(
        self,
        credentials: ICredentialResolver,
        *,
        client: httpx.AsyncClient | None = None,
        api_root: str = API_ROOT,
        credential_name: str = CREDENTIAL_NAME,
    ) -> None:
        self._credentials = credentials
        self._client = client
        self._owns_client = client is None
        self._api_root = api_root.rstrip("/")
        self._credential_name = credential_name
        self._token: str | None = None

    @property
    def channel(self) -> ChannelName:
        return ChannelName.TELEGRAM

    def capabilities(self) -> frozenset[ChannelCapability]:
        return CAPABILITIES

    async def aclose(self) -> None:
        """Close the HTTP client, if this adapter created it.

        An injected client belongs to the caller — closing someone else's
        client is how a shared connection pool dies mid-request.
        """
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    def normalize_inbound(self, raw_payload: Mapping[str, Any]) -> Result[InboundMessage]:
        """Turn one Telegram ``Update`` into the internal schema.

        Non-message updates (edits, callback queries, channel posts,
        my_chat_member) are rejected as MALFORMED_PAYLOAD rather than
        raising. They are normal traffic this phase has no handler for —
        an expected condition, not a fault — and the poller skips them.
        """
        message = raw_payload.get("message")
        if not isinstance(message, Mapping):
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message="Update carries no 'message'; not a plain incoming message.",
            )
        chat = message.get("chat")
        sender = message.get("from")
        text = message.get("text")
        if not isinstance(chat, Mapping) or "id" not in chat:
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message="Message carries no chat id.",
            )
        if not isinstance(text, str):
            # Photos, stickers, voice notes. Media handling arrives with
            # the phase that can do something with it; until then, saying
            # so beats storing an empty body.
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message="Message carries no text; non-text messages are not handled yet.",
            )

        chat_id = str(chat["id"])
        peer_id = str(sender["id"]) if isinstance(sender, Mapping) and "id" in sender else chat_id
        return Ok(
            InboundMessage(
                channel=ChannelName.TELEGRAM,
                external_thread_id=chat_id,
                external_message_id=message_identity(chat_id, message.get("message_id")),
                peer_id=peer_id,
                text=text,
                received_at=_epoch_to_datetime(message.get("date")),
                peer_display_name=_display_name(sender),
                reply_to_message_id=_replied_to(chat_id, message),
                conversation_kind=_conversation_kind(chat.get("type")),
            )
        )

    async def fetch_updates(
        self, *, offset: int | None = None, timeout: int = POLL_TIMEOUT_SECONDS
    ) -> Result[list[dict[str, Any]]]:
        """One ``getUpdates`` long poll.

        Returns raw updates; the caller normalizes. Kept separate from
        ``normalize_inbound`` so the same normalizer serves a webhook
        later, and so the polling loop lives outside the transport.
        """
        params: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        result = await self._call("getUpdates", params, timeout=timeout + REQUEST_TIMEOUT_SECONDS)
        if isinstance(result, ErrorResult):
            return result
        payload = result.value
        updates = payload if isinstance(payload, list) else []
        return Ok([update for update in updates if isinstance(update, dict)])

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def send_message(self, request: SendRequest) -> Result[SendReceipt]:
        body: dict[str, Any] = {
            "chat_id": request.external_thread_id,
            "text": request.text,
        }
        if request.reply_to_message_id is not None:
            body["reply_to_message_id"] = _vendor_message_id(request.reply_to_message_id)
        if request.buttons:
            # One row. A decision card offers a handful of mutually
            # exclusive actions, and stacking them vertically on a phone
            # buries the last one.
            body["reply_markup"] = {
                "inline_keyboard": [
                    [
                        {"text": button.label, "callback_data": button.action}
                        for button in request.buttons
                    ]
                ]
            }
        result = await self._call("sendMessage", body)
        if isinstance(result, ErrorResult):
            return result
        sent = result.value
        if not isinstance(sent, Mapping):  # pragma: no cover - API contract
            return ErrorResult(
                code=ChannelErrorCode.TRANSPORT_FAILURE,
                message="sendMessage returned an unexpected result shape.",
            )
        return Ok(
            SendReceipt(
                channel=ChannelName.TELEGRAM,
                external_thread_id=request.external_thread_id,
                external_message_id=message_identity(
                    request.external_thread_id, sent.get("message_id")
                ),
                idempotency_key=request.idempotency_key,
                sent_at=_epoch_to_datetime(sent.get("date")),
            )
        )

    def normalize_callback(self, raw_payload: Mapping[str, Any]) -> Result[InboundCallback]:
        """Turn one ``callback_query`` update into the internal schema."""
        query = raw_payload.get("callback_query")
        if not isinstance(query, Mapping) or "id" not in query:
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message="Update carries no 'callback_query'.",
            )
        data = query.get("data")
        if not isinstance(data, str) or not data:
            # A tap with no payload is one this system did not create;
            # the only buttons in these chats are ours.
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message="Callback carries no data.",
            )
        message = query.get("message")
        chat = message.get("chat") if isinstance(message, Mapping) else None
        if not isinstance(chat, Mapping) or "id" not in chat:
            return ErrorResult(
                code=ChannelErrorCode.MALFORMED_PAYLOAD,
                message="Callback carries no chat id; it cannot be authorized.",
            )
        sender = query.get("from")
        chat_id = str(chat["id"])
        return Ok(
            InboundCallback(
                channel=ChannelName.TELEGRAM,
                callback_id=str(query["id"]),
                external_thread_id=chat_id,
                peer_id=(
                    str(sender["id"])
                    if isinstance(sender, Mapping) and "id" in sender
                    else chat_id
                ),
                action=data,
                message_id=(
                    message_identity(chat_id, message.get("message_id"))
                    if isinstance(message, Mapping)
                    else None
                ),
            )
        )

    async def answer_callback(self, callback_id: str, text: str = "") -> Result[None]:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        result = await self._call("answerCallbackQuery", payload)
        return Ok(None) if not isinstance(result, ErrorResult) else result

    async def edit_message(
        self, external_thread_id: str, external_message_id: str, text: str
    ) -> Result[None]:
        result = await self._call(
            "editMessageText",
            {
                "chat_id": external_thread_id,
                "message_id": _vendor_message_id(external_message_id),
                "text": text,
            },
        )
        return Ok(None) if not isinstance(result, ErrorResult) else result

    async def delete_message(
        self, external_thread_id: str, external_message_id: str
    ) -> Result[None]:
        """``deleteMessage``.

        Telegram's documented rule is that a bot may delete its own
        outgoing message within 48 hours of sending it, and
        ``tests/integration/test_telegram_live.py`` confirms against the
        live API that a delete well outside the 90-second recall window
        is still accepted. So the vendor is not the binding constraint —
        which is precisely why the caller enforces its own deadline
        first: left to Telegram, the safety window would be two days
        long. A refusal here is still treated as a reason to fall back to
        an edit, because the documented rule is not the only way a delete
        can fail.
        """
        result = await self._call(
            "deleteMessage",
            {
                "chat_id": external_thread_id,
                "message_id": _vendor_message_id(external_message_id),
            },
        )
        return Ok(None) if not isinstance(result, ErrorResult) else result

    async def fetch_thread(self, thread_id: str, limit: int) -> Result[list[ChannelMessage]]:
        """Not available on the Bot API, and said so rather than faked.

        A bot cannot read a chat's history: ``getUpdates`` delivers only
        what arrives while it is listening, and there is no
        history endpoint. Returning an empty list would look like an empty
        conversation. ChannelManager reads stored history instead, which
        is what callers actually want.
        """
        del thread_id, limit
        return ErrorResult(
            code=ChannelErrorCode.CAPABILITY_UNSUPPORTED,
            message=(
                "The Telegram Bot API exposes no chat-history endpoint; "
                "read stored history through ChannelManager.fetch_thread."
            ),
        )

    async def health_check(self) -> Result[HealthReport]:
        result = await self._call("getMe", {})
        if isinstance(result, ErrorResult):
            return Ok(
                HealthReport(
                    status=HealthReport.UNHEALTHY,
                    checks={"getMe": str(result.code), "reason": result.message},
                )
            )
        identity = result.value if isinstance(result.value, Mapping) else {}
        return Ok(
            HealthReport(
                status=HealthReport.HEALTHY,
                checks={
                    "getMe": "ok",
                    "bot_username": str(identity.get("username", "")),
                },
            )
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _call(
        self, method: str, payload: Mapping[str, Any], *, timeout: float = REQUEST_TIMEOUT_SECONDS
    ) -> Result[Any]:
        resolved = await self._resolve_token()
        if isinstance(resolved, ErrorResult):
            return resolved
        client = self._require_client()
        url = f"{self._api_root}/bot{resolved.value.secret}/{method}"
        try:
            response = await client.post(url, json=dict(payload), timeout=timeout)
        except httpx.TimeoutException:
            # Note what is NOT here: str(exc). httpx puts the request URL
            # into several exception messages, and the URL contains the
            # bot token.
            return ErrorResult(
                code=ChannelErrorCode.TRANSPORT_FAILURE,
                message=f"Telegram {method} timed out.",
            )
        except httpx.HTTPError as exc:
            return ErrorResult(
                code=ChannelErrorCode.TRANSPORT_FAILURE,
                message=f"Telegram {method} failed: {type(exc).__name__}.",
            )
        return self._interpret(method, response)

    def _interpret(self, method: str, response: httpx.Response) -> Result[Any]:
        if response.status_code == 429:
            return ErrorResult(
                code=ChannelErrorCode.RATE_LIMITED,
                message=f"Telegram rate-limited {method}.",
            )
        try:
            body = response.json()
        except ValueError:
            return ErrorResult(
                code=ChannelErrorCode.TRANSPORT_FAILURE,
                message=f"Telegram {method} returned a non-JSON body ({response.status_code}).",
            )
        if not isinstance(body, Mapping) or not body.get("ok"):
            description = ""
            if isinstance(body, Mapping):
                description = str(body.get("description", ""))
            if response.status_code == 401:
                return ErrorResult(
                    code=ChannelErrorCode.CREDENTIAL_UNAVAILABLE,
                    message=f"Telegram rejected the bot token on {method}.",
                )
            return ErrorResult(
                code=ChannelErrorCode.TRANSPORT_FAILURE,
                message=f"Telegram {method} failed ({response.status_code}): {description}",
            )
        return Ok(body.get("result"))

    async def _resolve_token(self) -> Result[_Token]:
        if self._token is not None:
            return Ok(_Token(self._token))
        resolved = await self._credentials.resolve(self._credential_name)
        if isinstance(resolved, ErrorResult):
            return resolved
        self._token = resolved.value.value
        return Ok(_Token(self._token))

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)
        return self._client


class _Token:
    """Carries the token without letting it print.

    Same reasoning as ``ResolvedCredential.__repr__``: this value is one
    ``logger.exception`` away from a log line for as long as it exists as
    a bare string in a frame.

    The attribute is ``secret`` rather than ``value`` deliberately. When
    it was ``value``, ``result.value.value`` read as a plausible unwrap of
    the ``Result`` alone — and an f-string given the wrapper instead of
    the string silently interpolated this repr into the request URL,
    producing a 404 against a redaction string. A name that cannot be
    confused with ``Result.value`` makes that mistake unwriteable.
    """

    __slots__ = ("secret",)

    def __init__(self, secret: str) -> None:
        self.secret = secret

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "<telegram token redacted>"


GROUP_CHAT_TYPES = frozenset({"group", "supergroup", "channel"})
"""Telegram's ``chat.type`` values that mean more than two parties.
"private" is the only direct one; anything unrecognised is treated as a
group, because the failure that matters is a group governed as a private
chat, not the reverse."""


def _conversation_kind(chat_type: Any) -> ConversationKind:
    if chat_type == "private":
        return ConversationKind.DIRECT
    return ConversationKind.GROUP


def _replied_to(chat_id: str, message: Mapping[str, Any]) -> str | None:
    """The composite id of the message this one replies to, if any."""
    replied = message.get("reply_to_message")
    if not isinstance(replied, Mapping) or "message_id" not in replied:
        return None
    return message_identity(chat_id, replied.get("message_id"))


def _vendor_message_id(external_message_id: str) -> str:
    """Strip our chat prefix back off.

    ``message_identity`` composes ``{chat_id}:{message_id}`` because
    Telegram's own id is unique per chat rather than per bot. Every call
    back INTO Telegram needs the vendor's half again, and doing that
    inline at three call sites is how one of them eventually forgets.
    """
    return external_message_id.rsplit(":", 1)[-1]


def _display_name(sender: Any) -> str | None:
    if not isinstance(sender, Mapping):
        return None
    username = sender.get("username")
    if isinstance(username, str) and username:
        return f"@{username}"
    parts = [str(sender[key]) for key in ("first_name", "last_name") if sender.get(key)]
    return " ".join(parts) or None


def _epoch_to_datetime(value: Any) -> datetime:
    """Telegram sends Unix seconds. A missing or unusable date falls back
    to now rather than failing the message — the timestamp is metadata,
    and losing a real message over it would be the wrong trade."""
    try:
        return datetime.fromtimestamp(int(value), tz=UTC)
    except (TypeError, ValueError, OSError, OverflowError):
        return datetime.now(UTC)
