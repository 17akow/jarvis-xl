"""Channel layer — the external surface domain (COWORK_ZONE.md §3.2).

The only part of the system permitted to talk to Telegram or an inbox
vendor. See ``models.py`` for the package's import surface,
``rate_limit.py`` for the outbound token bucket, ``channel_manager.py``
for normalization/idempotency/limiting, and ``adapters/`` for the
per-vendor transports.
"""
