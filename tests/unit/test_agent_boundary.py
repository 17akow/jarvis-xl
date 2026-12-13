"""Phase 2E — the Agent holds no infrastructure it shouldn't (Task 4,
mirroring the 2A SDK-boundary test).

Structural, import-level proof that the Agent layer grants no new authority: it
imports NO provider SDK, NO ``ServiceRegistry`` (the composition root's DI
container), and NO credential machinery. Everything it touches — the Tool
Manager and the ``ILLMProvider`` interface — is an abstraction injected at the
boundary. Weakening this would require importing one of the banned modules here,
which this test refuses.
"""

from __future__ import annotations

import ast
from pathlib import Path

AGENTS_ROOT = Path(__file__).resolve().parents[2] / "backend" / "agents"

# Modules the Agent layer must never import. Each maps to why.
_BANNED_IMPORTS: dict[str, str] = {
    "google": "a provider SDK (agents drive tool-calling via ILLMProvider, not a SDK)",
    "anthropic": "a provider SDK (agents drive tool-calling via ILLMProvider, not a SDK)",
    "keyring": "credential storage (agents never touch credentials)",
    "backend.core.container": "the ServiceRegistry (only bootstrap may hold it)",
    "backend.security.secrets": "API-key / HMAC-key access (agents hold no credential)",
    "backend.security.git_credentials": "scoped push credentials (agents hold no credential)",
}


def _imported_modules(source: str) -> set[str]:
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _matches_banned(imported: str) -> str | None:
    for banned, reason in _BANNED_IMPORTS.items():
        if imported == banned or imported.startswith(banned + "."):
            return reason
    return None


def test_agent_layer_imports_no_sdk_registry_or_credential() -> None:
    offenders: list[str] = []
    for path in AGENTS_ROOT.rglob("*.py"):
        for imported in _imported_modules(path.read_text()):
            reason = _matches_banned(imported)
            if reason is not None:
                offenders.append(
                    f"{path.relative_to(AGENTS_ROOT.parent.parent)} imports {imported!r} — {reason}"
                )

    assert offenders == [], (
        "The Agent layer must grant no new authority (AGENTS.md §4/§26): it may "
        f"not import a provider SDK, the ServiceRegistry, or any credential module. {offenders}"
    )


def test_agent_layer_does_touch_the_tool_manager_and_provider_interface() -> None:
    """Sanity check the ban above isn't vacuous: the agents genuinely go
    through the Tool Manager and the ILLMProvider interface (the allowed path).
    """
    all_imports: set[str] = set()
    for path in AGENTS_ROOT.rglob("*.py"):
        all_imports.update(_imported_modules(path.read_text()))

    assert "backend.managers.tool_manager" in all_imports
    assert "backend.core.interfaces" in all_imports
