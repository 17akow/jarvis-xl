"""Credential resolution (COWORK_ZONE.md §14, SECURITY.md §6).

The two things worth asserting about a credential seam: a missing
credential comes back as a handled failure rather than an exception, and
a resolved credential cannot print itself into a log line.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from backend.core.interfaces import CredentialErrorCode, ResolvedCredential
from backend.core.result import ErrorResult, Ok
from backend.security.credentials import StaticCredentialResolver


async def test_resolves_a_configured_credential() -> None:
    resolver = StaticCredentialResolver({"telegram_bot": "123:ABC"})

    result = await resolver.resolve("telegram_bot")

    assert isinstance(result, Ok)
    assert result.value.value == "123:ABC"
    assert result.value.expires_at is None


async def test_missing_credential_is_a_returned_failure_not_a_raise() -> None:
    """An unconfigured channel is a normal startup state (§14). The caller
    disables that channel; it does not crash the process."""
    resolver = StaticCredentialResolver({})

    result = await resolver.resolve("telegram_bot")

    assert isinstance(result, ErrorResult)
    assert result.code == CredentialErrorCode.NOT_FOUND


async def test_expired_credential_is_refused_rather_than_handed_over() -> None:
    """Better one clear failure here than an opaque vendor 401 two layers
    away."""
    past = datetime.now(UTC) - timedelta(seconds=1)
    resolver = StaticCredentialResolver({"vault_lease": "tok"}, expires_at={"vault_lease": past})

    result = await resolver.resolve("vault_lease")

    assert isinstance(result, ErrorResult)
    assert result.code == CredentialErrorCode.EXPIRED


def test_repr_never_exposes_the_value() -> None:
    """These land in tracebacks and debugger frames — every place
    SECURITY.md §6 is about."""
    credential = ResolvedCredential(name="telegram_bot", value="123:SUPERSECRET")

    assert "SUPERSECRET" not in repr(credential)
    assert "SUPERSECRET" not in str(credential)
    assert "SUPERSECRET" not in f"{credential}"
    assert "redacted" in repr(credential)
