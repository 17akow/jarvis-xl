"""Enforces MODEL_PROVIDER.md §19 ("Provider changes must not affect
agents") at the import level: each provider SDK may be imported only in
its own adapter file(s) under ``backend/providers/`` — and nowhere else.
Extended in Phase 2A2 to cover both ``google.genai`` and ``anthropic``;
extended in Phase 8 so ``google`` was allowed in a second Gemini adapter,
``gemini_live.py``; extended again in Phase 10 for ``gemini_tts.py``,
which drives that same Live wire protocol as a read-aloud engine for the
assistant's speaking voice rather than as a conversational session. Phase
12 deleted ``gemini_live.py`` along with the rest of the Live subsystem,
so the Gemini SDK is back to two adapters — but ``gemini_tts.py`` still
speaks the Live protocol, which is why it remains a separate adapter from
``gemini.py`` rather than folding back into it.

Extend the table below, don't bypass it, when a provider SDK gains another
adapter or a third provider is added.
"""

from __future__ import annotations

import ast
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"

# Provider SDK root package name -> the file(s) allowed to import it. A
# single SDK may have more than one adapter file (e.g. Gemini's discrete
# vs. Live protocols); every other file importing the SDK is a violation.
ALLOWED_SDK_IMPORTS: dict[str, tuple[Path, ...]] = {
    "google": (
        BACKEND_ROOT / "providers" / "gemini.py",
        BACKEND_ROOT / "providers" / "gemini_tts.py",
        # Phase 11: the cloud EAR, for the one language the local model
        # cannot do. A fourth Gemini adapter rather than a branch inside an
        # existing one — it speaks a different protocol (discrete
        # generate_content) and carries its own credential, exactly the
        # split that keeps voice_manager.py free of the secret store.
        BACKEND_ROOT / "providers" / "gemini_stt.py",
        # Phase 12: Google Search grounding, behind IWebSearch. Same split
        # again — it carries the credential so backend/tools/web.py, which
        # is a governed tool and must stay free of the secret store, does
        # not have to.
        BACKEND_ROOT / "providers" / "gemini_search.py",
        # Phase 12: eyes, behind IVision. Same split for the sharpest
        # version of the reason yet — backend/tools/screen.py sends the
        # owner's screen somewhere, and is the last file that should also
        # be able to reach the keychain.
        BACKEND_ROOT / "providers" / "gemini_vision.py",
    ),
    "anthropic": (BACKEND_ROOT / "providers" / "anthropic.py",),
}


def _imported_root_packages(source: str) -> set[str]:
    tree = ast.parse(source)
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_provider_sdks_are_imported_only_inside_their_own_adapter() -> None:
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        imported = _imported_root_packages(path.read_text())
        for sdk_root, allowed_files in ALLOWED_SDK_IMPORTS.items():
            if sdk_root in imported and path not in allowed_files:
                offenders.append(f"{path.relative_to(BACKEND_ROOT.parent)} imports {sdk_root!r}")

    allowed_display = {
        k: [str(p.relative_to(BACKEND_ROOT.parent)) for p in v]
        for k, v in ALLOWED_SDK_IMPORTS.items()
    }
    assert offenders == [], (
        f"Provider SDK imported outside its own adapter: {offenders}. Each SDK "
        f"may only be imported in its designated file(s) (MODEL_PROVIDER.md §19): {allowed_display}"
    )


def test_each_adapter_actually_imports_its_own_sdk() -> None:
    """Sanity check the test above isn't vacuously passing because an
    allowed file no longer imports its SDK at all.
    """
    for sdk_root, allowed_files in ALLOWED_SDK_IMPORTS.items():
        for allowed_file in allowed_files:
            imported = _imported_root_packages(allowed_file.read_text())
            assert sdk_root in imported, f"{allowed_file} no longer imports {sdk_root!r}"
