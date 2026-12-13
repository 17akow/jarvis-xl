"""Credential resolution for adapters (COWORK_ZONE.md §14).

``secrets.py`` is *storage*: it knows the OS keychain and nothing else.
This module is *delivery*: it implements ``ICredentialResolver`` so a
channel adapter can be handed a credential without knowing where
credentials live.

**Why not have adapters call ``get_api_key`` directly.** It would work,
and it would be one import shorter. It would also mean every adapter
depends on the keychain concretely — untestable without a real keychain
entry, unmockable without patching a module-level function, and
impossible to point at a vault later without touching every adapter.
§14's "adapters receive resolved credentials" is a dependency direction,
not a phrasing preference. The resolver is the seam.

**Naming.** Credential names are the adapter's vocabulary
(``"telegram_bot"``), not the store's. ``KeychainCredentialResolver``
maps them onto ``secrets.py``'s provider-keyed layout, so renaming a
keychain entry later is one line here rather than a grep across
adapters.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime

from backend.core.interfaces import (
    CredentialErrorCode,
    ICredentialResolver,
    ResolvedCredential,
)
from backend.core.logging import register_secret
from backend.core.result import ErrorResult, Ok, Result
from backend.security.secrets import MissingAPIKeyError, get_api_key


class KeychainCredentialResolver(ICredentialResolver):
    """Resolves credentials from the OS keychain via ``secrets.py``.

    The one production implementation, and the only place in the channel
    layer that touches a real secret.
    """

    async def resolve(self, name: str) -> Result[ResolvedCredential]:
        try:
            # keyring is a blocking system call — on macOS it can even
            # surface an OS authorization prompt. Off the event loop it
            # goes (COWORK_ZONE.md §12: no blocking call in a request
            # path). ``get_api_key`` also registers the value with the
            # log redaction set, so this is the point at which the secret
            # becomes unloggable.
            value = await asyncio.to_thread(get_api_key, name)
        except MissingAPIKeyError:
            return ErrorResult(
                code=CredentialErrorCode.NOT_FOUND,
                message=(
                    f"No credential stored under '{name}'. "
                    f"Run: python scripts/setup/store_api_key.py {name}"
                ),
            )
        # The OS keychain stores a string and no expiry alongside it.
        # ``expires_at=None`` is therefore the accurate answer here, not a
        # placeholder — see ResolvedCredential's docstring.
        return Ok(ResolvedCredential(name=name, value=value))


class StaticCredentialResolver(ICredentialResolver):
    """Resolves from an in-memory mapping supplied at construction.

    Not only a test double, though tests are its main user: it is also
    the right implementation when a credential legitimately comes from
    somewhere other than the keychain (a CI-injected value, an
    already-resolved token passed down from a caller). Keeping it a real
    class rather than a test fixture means the injection seam is
    exercised by production code paths too.

    Values are registered for log redaction the same way the keychain
    path registers them — a fabricated token in a test should be no more
    loggable than a real one, or the redaction path only ever runs in
    production, where nobody is watching it.
    """

    def __init__(
        self,
        credentials: Mapping[str, str],
        *,
        expires_at: Mapping[str, datetime] | None = None,
    ) -> None:
        self._credentials = dict(credentials)
        self._expires_at = dict(expires_at or {})
        for value in self._credentials.values():
            register_secret(value)

    async def resolve(self, name: str) -> Result[ResolvedCredential]:
        value = self._credentials.get(name)
        if value is None:
            return ErrorResult(
                code=CredentialErrorCode.NOT_FOUND,
                message=f"No credential configured under '{name}'.",
            )
        credential = ResolvedCredential(
            name=name,
            value=value,
            expires_at=self._expires_at.get(name),
        )
        if credential.is_expired(datetime.now(UTC)):
            # Refused rather than returned. A resolver that hands over a
            # value it knows is dead turns one clear failure here into an
            # opaque 401 from a vendor two layers away.
            return ErrorResult(
                code=CredentialErrorCode.EXPIRED,
                message=f"Credential '{name}' expired at {credential.expires_at}.",
            )
        return Ok(credential)
