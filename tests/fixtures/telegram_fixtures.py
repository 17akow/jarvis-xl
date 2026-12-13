"""Recorded-shape Telegram ``Update`` payloads.

These are the Bot API's documented shapes with the fields this phase
reads, trimmed of what it does not. They are *shapes*, not captures from
a live account — which is fine for Telegram, because the live test in
``tests/integration/test_telegram_live.py`` runs the same normalizer
against the real API, so a drift between these and reality fails there.

That is exactly the guarantee the Manychat adapter could not have, which
is why it waits for Phase 3 and a real account rather than shipping with
fixtures nobody has checked against a vendor.
"""

from __future__ import annotations

from typing import Any

MESSAGE_UPDATE: dict[str, Any] = {
    "update_id": 100_001,
    "message": {
        "message_id": 77,
        "from": {"id": 9001, "is_bot": False, "first_name": "Alex", "username": "alex"},
        "chat": {"id": 5551212, "type": "private"},
        "date": 1_700_000_000,
        "text": "hello there",
    },
}

NON_TEXT_UPDATE: dict[str, Any] = {
    "update_id": 100_002,
    "message": {
        "message_id": 78,
        "from": {"id": 9001, "is_bot": False, "first_name": "Alex"},
        "chat": {"id": 5551212, "type": "private"},
        "date": 1_700_000_060,
        "sticker": {"file_id": "abc", "emoji": "👍"},
    },
}


def edited_message_update() -> dict[str, Any]:
    """An update carrying no ``message`` key at all."""
    return {
        "update_id": 100_003,
        "edited_message": {
            "message_id": 77,
            "chat": {"id": 5551212, "type": "private"},
            "date": 1_700_000_120,
            "text": "hello there (edited)",
        },
    }


def message_update(
    *, update_id: int, message_id: int, chat_id: int = 5551212, text: str = "ping"
) -> dict[str, Any]:
    """One message update with the ids a test wants to control."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "from": {"id": 9001, "is_bot": False, "first_name": "Alex", "username": "alex"},
            "chat": {"id": chat_id, "type": "private"},
            "date": 1_700_000_000 + update_id,
            "text": text,
        },
    }
