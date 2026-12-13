"""API key storage via the OS keychain.

Per docs/MODEL_PROVIDER.md §17 ("Secure API key storage... API keys
must never appear in logs") and docs/SECURITY.md §6 ("Never hardcode
secrets... mask secrets in logs"), this module is the only place in the
codebase that reads or writes an LLM provider's API key. Keys are
stored via the ``keyring`` library, which uses the OS-native credential
store (macOS Keychain, Windows Credential Locker, the Freedesktop
Secret Service on Linux) — not a plaintext ``.env`` file, not an
environment variable.

**Deviation from SECURITY.md §6's literal wording, stated explicitly:**
§6 names "environment variables" as where secrets are stored. This
module uses the OS keychain instead, per this phase's explicit
instruction ("Add the keyring library... No .env for secrets"). An OS
keychain is strictly more secure than a plaintext env var or ``.env``
file — access-controlled by the OS, encrypted at rest, and not visible
via ``ps``/``/proc``/shell history/process-environment dumps the way an
env var is. It satisfies §6's actual intent (never hardcode, mask in
logs, secure storage — MODEL_PROVIDER.md §17 says exactly "secure API
key storage") more strongly than its literal example mechanism, not
less.

Keyed by provider name (``get_api_key("gemini")``) so a second
provider's key can be stored alongside it later — the next phase's
second provider — without redesigning this module. Only one provider's
key is ever written or read this phase.
"""

from __future__ import annotations

import secrets as _secrets

import keyring

from backend.core.logging import register_secret

_KEYCHAIN_SERVICE = "jarvis"
_AUDIT_HMAC_KEY_NAME = "audit_hmac_key"


class MissingAPIKeyError(Exception):
    """Raised when a provider's API key is not in the OS keychain.

    Startup fails fast on this rather than falling back to anything —
    per this phase's explicit instruction, a chat feature that starts
    successfully and only fails on the first real request is a worse
    failure mode than refusing to start with a clear, actionable message.
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(
            f"No API key found for provider '{provider}' in the OS keychain. "
            f"Run: python scripts/setup/store_api_key.py {provider}"
        )


def get_api_key(provider: str) -> str:
    """Return the stored API key for ``provider``.

    Raises ``MissingAPIKeyError`` if none is stored. On success,
    registers the key with ``backend.core.logging``'s redaction set so
    it can never reach a log line, however it's later used.
    """
    key = keyring.get_password(_KEYCHAIN_SERVICE, _key_name(provider))
    if not key:
        raise MissingAPIKeyError(provider)
    register_secret(key)
    return key


def set_api_key(provider: str, key: str) -> None:
    """Store ``key`` as the API key for ``provider``, overwriting any existing value."""
    keyring.set_password(_KEYCHAIN_SERVICE, _key_name(provider), key)
    register_secret(key)


def _key_name(provider: str) -> str:
    return f"{provider}_api_key"


def get_or_create_hmac_key() -> bytes:
    """Return the audit-log HMAC key from the OS keychain, creating a fresh
    random one on first use (Phase 2D, Task 4).

    Stored the same way as an API key — OS keychain, never a plaintext
    file, never an env var — and registered for log redaction so it can
    never reach a log line. This is the key that upgrades the audit chain
    from "detectable if recomputed" to "tampering requires a key JARVIS
    never writes to the log and never hands to the sandbox." The hex string
    is stored; the raw bytes are returned for ``hmac``.
    """
    stored = keyring.get_password(_KEYCHAIN_SERVICE, _AUDIT_HMAC_KEY_NAME)
    if not stored:
        stored = _secrets.token_hex(32)
        keyring.set_password(_KEYCHAIN_SERVICE, _AUDIT_HMAC_KEY_NAME, stored)
    register_secret(stored)
    return stored.encode("utf-8")
