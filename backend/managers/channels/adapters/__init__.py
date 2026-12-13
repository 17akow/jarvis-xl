"""Per-vendor transports (COWORK_ZONE.md §4.2).

One adapter per external surface. An adapter moves bytes: no
conversation state, no content decisions, no model calls. See
``telegram_bot_adapter.py`` for the real Telegram transport and
``fake_channel_adapter.py`` for the in-memory stand-in every adapter is
required to ship alongside it (§17).

``ManychatInstagramAdapter`` is not here. It belongs to §18's Phase 3,
where a real Instagram Business account and real recorded payloads
arrive with it — see the package docs for why fixtures written from
guessed payload shapes were rejected.
"""
