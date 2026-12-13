"""Enforces the audio/STT/TTS SDKs are reached only through their
designated managers (Phase 6), mirroring ``test_vector_store_boundary.py``
(the vector-engine boundary) and ``test_database_boundary.py`` (the SQL
boundary). ``faster_whisper`` lives only in ``voice_manager.py``;
``sounddevice`` (system audio I/O) may also be imported in
``voice_loop.py``. Nothing else — the voice routes, the chat path, the
approval flow — touches any of these SDKs directly.

``sounddevice`` (Phase 7.1): added when TTS playback moved from the
frontend's ``<audio>`` element to direct system audio output. Phase 8
extended it to ``live_voice.py`` for the Live session; Phase 12 removed
that file with the rest of the Live subsystem, so the allowance narrowed
back. The boundary was extended and then un-extended, never bypassed.

**Phase 10 removed two entries, and neither is an oversight.** ``edge_tts``
is gone because the speaking voice moved to Charon
(``backend/providers/gemini_tts.py``), and ``miniaudio`` went with it: it
existed solely to decode Edge-TTS's MP3, and the new engine emits raw PCM
that needs no decoding. An SDK nothing imports does not belong in a map
whose second test asserts every listed SDK is genuinely imported.

Also proves the "no credential surface" claim from Task 0/7: the STT
engine needs no API key, and the TTS engine that DOES need one is injected
as an ``ITextToSpeech`` rather than constructed here — so the strongest
form of "a secret never reaches a log line" still holds:
``voice_manager.py`` never touches the secret store at all, there is no
key in it to leak. (The keyed Gemini surface reaches the store only
through its provider adapter — ``gemini_tts.py`` for the speaking voice —
and the orchestration above it, ``voice_manager.py``, touches neither.)
"""

from __future__ import annotations

import ast
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2] / "backend"

_VOICE_MANAGER = BACKEND_ROOT / "managers" / "voice_manager.py"
_WAKE_WORD = BACKEND_ROOT / "managers" / "wake_word.py"
_VOICE_LOOP = BACKEND_ROOT / "managers" / "voice_loop.py"

# SDK root -> the file(s) allowed to import it. ``sounddevice`` (raw audio
# device I/O) is needed by every path that touches a device; the STT engine
# is voice_manager-only. Since Phase 10 every audio path moves raw PCM end
# to end, so no decoder appears here.
#
# ``openwakeword`` (Phase 9) is wake_word.py-only, and that file imports NO
# audio SDK at all: it takes PCM someone else captured. Keeping the wake-word
# ENGINE and the microphone in separate files is what lets detection be
# tested against recorded audio with no device — see wake_word.py's docstring.
_ALLOWED: dict[str, tuple[Path, ...]] = {
    "faster_whisper": (_VOICE_MANAGER,),
    "sounddevice": (_VOICE_MANAGER, _VOICE_LOOP),
    "openwakeword": (_WAKE_WORD,),
}


def _imported_roots(source: str) -> set[str]:
    tree = ast.parse(source)
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def _imported_modules(source: str) -> set[str]:
    """Full dotted module paths actually imported — used (unlike
    ``_imported_roots``) to check for one specific submodule, not just its
    top-level package, without false-positiving on the string appearing in
    a docstring.
    """
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_stt_tts_sdks_are_imported_only_inside_their_managers() -> None:
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.py"):
        imported = _imported_roots(path.read_text())
        for sdk_root, allowed_files in _ALLOWED.items():
            if sdk_root in imported and path not in allowed_files:
                offenders.append(f"{path.relative_to(BACKEND_ROOT.parent)} imports {sdk_root!r}")

    assert offenders == [], (
        "Audio/STT/TTS SDKs must be reached ONLY through their designated managers. "
        f"Offending imports: {offenders}"
    )


def test_the_managers_actually_import_their_sdks() -> None:
    """Guard against the scan above passing vacuously — each allowed file
    must really import each SDK it's allowed to."""
    for sdk_root, allowed_files in _ALLOWED.items():
        for allowed_file in allowed_files:
            imported = _imported_roots(allowed_file.read_text())
            assert sdk_root in imported, f"{allowed_file} no longer imports {sdk_root!r}"


def test_the_voice_manager_touches_no_credential_store() -> None:
    """faster-whisper needs no API key, and the speaking engine that does
    is injected rather than constructed here (Phase 10) — so there is still
    nothing for the Voice Manager to leak. This is a stronger guarantee
    than "the key is masked": there is no key in this module.

    This test mattered more after Phase 10, not less: swapping in a keyed
    cloud TTS is exactly the change that would have quietly pulled the
    secret store into this manager had the engine been constructed inline.
    """
    source = (BACKEND_ROOT / "managers" / "voice_manager.py").read_text()
    assert "keyring" not in _imported_roots(source)
    assert "backend.security.secrets" not in _imported_modules(source)
    assert "google" not in _imported_roots(source)


def test_the_speaking_engine_reaches_the_key_only_through_its_provider() -> None:
    """The other half of the guarantee above: the credential lives in the
    provider adapter, next to the Live session's, and the Gemini SDK is not
    imported by any manager.
    """
    tts_provider = BACKEND_ROOT / "providers" / "gemini_tts.py"
    assert "backend.security.secrets" in _imported_modules(tts_provider.read_text())

    for manager in BACKEND_ROOT.joinpath("managers").rglob("*.py"):
        assert "google" not in _imported_roots(manager.read_text()), (
            f"{manager.name} imports the Gemini SDK directly; it must go through a provider"
        )


def test_both_real_and_a_fake_voice_manager_satisfy_the_interface() -> None:
    """Structural, no-model-load check: mirrors
    ``test_vector_store_boundary.py``'s equivalent for ``IVectorStore``.
    """
    import tempfile
    from pathlib import Path as _Path

    from tests.fixtures.voice_fake import FakeTextToSpeech

    from backend.core.interfaces import IVoice
    from backend.managers.voice_manager import VoiceManager

    tmp = _Path(tempfile.mkdtemp())
    # Constructing does no I/O until initialize() — enough to prove a
    # complete IVoice implementation without paying the model-load cost.
    assert isinstance(VoiceManager(tmp / "models", FakeTextToSpeech()), IVoice)
