"""Voice REST endpoints (Phase 6) through the real app wiring —
``backend.bootstrap.create_app`` — with the FakeVoiceManager for the
fast/shape-level tests and the REAL VoiceManager (marked ``integration``)
for the real audio round trip. Mirrors ``test_chat_api.py``'s pattern.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.fake_provider import FakeProvider
from tests.fixtures.voice_fake import FakeVoiceManager

from backend.bootstrap import create_app
from backend.managers.voice_manager import VoiceManager
from backend.memory.conversation import InMemoryConversationMemory
from backend.providers.gemini_tts import GeminiCharonTTS


def _speak(text: str, language: str | None = None) -> bytes:
    """Real synthesized speech, as a SOURCE of audio for the transcribe
    tests below — not an assertion about TTS itself (that lives in
    ``tests/unit/test_voice_manager.py``).

    These tests used to get their audio from ``POST /synthesize``. That
    endpoint was removed once Phase 7.1 left it caller-less, so they call
    the manager directly instead — which is strictly better for their
    actual purpose anyway: they are about ``/transcribe`` handling real
    audio, and no longer fail for a reason belonging to a different
    endpoint. The STT model still needs no ``initialize()`` here — only the
    speaking engine does, since Phase 10 made it a keyed cloud API.
    """

    async def _synthesize() -> bytes:
        charon = GeminiCharonTTS()
        await charon.initialize()
        manager = VoiceManager(Path(tempfile.gettempdir()), charon)
        return await manager.synthesize(text, language=language)

    return asyncio.run(_synthesize())


@pytest.fixture
def fake_voice() -> FakeVoiceManager:
    return FakeVoiceManager(transcript="what time is it")


@pytest.fixture
def client(fake_voice: FakeVoiceManager) -> Iterator[TestClient]:
    app = create_app(
        providers={"gemini": FakeProvider(), "claude": FakeProvider()},  # type: ignore[dict-item]
        conversation_memory=InMemoryConversationMemory(),
        voice_manager=fake_voice,
    )
    with TestClient(app) as test_client:
        yield test_client


class TestTranscribeEndpoint:
    def test_returns_the_transcript_wrapped_in_the_api_envelope(
        self, client: TestClient, fake_voice: FakeVoiceManager
    ) -> None:
        response = client.post(
            "/api/v1/voice/transcribe",
            files={"audio": ("clip.webm", b"some audio bytes", "audio/webm")},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["data"]["transcript"] == "what time is it"
        assert body["data"]["language"] == "en"  # FakeVoiceManager's default
        assert fake_voice.transcribe_calls == [(b"some audio bytes", None)]

    def test_empty_audio_returns_an_empty_transcript_not_an_error(self, client: TestClient) -> None:
        response = client.post(
            "/api/v1/voice/transcribe", files={"audio": ("clip.webm", b"", "audio/webm")}
        )
        assert response.status_code == 200
        assert response.json()["data"]["transcript"] == ""
        assert response.json()["data"]["language"] is None

    def test_an_explicit_language_form_field_forces_decoding_and_is_passed_through(
        self, client: TestClient, fake_voice: FakeVoiceManager
    ) -> None:
        """The owner's per-session language preference (Auto/EN/UZ/RU),
        set client-side, arrives as a multipart form field and reaches the
        manager unchanged -- this is what forces Uzbek decoding instead of
        the unreliable auto-detect (see voice_manager.py's module note).
        """
        response = client.post(
            "/api/v1/voice/transcribe",
            files={"audio": ("clip.webm", b"some audio bytes", "audio/webm")},
            data={"language": "uz"},
        )
        assert response.status_code == 200
        assert response.json()["data"]["language"] == "uz"
        assert fake_voice.transcribe_calls == [(b"some audio bytes", "uz")]


class TestThereIsNoSynthesizeEndpoint:
    """TTS has exactly ONE way in: the ``speak_request`` WS message.

    A ``POST /api/v1/voice/synthesize`` returning ``audio/mpeg`` used to
    live here for a client that played the bytes itself. Phase 7.1 moved
    playback into the backend process, leaving it caller-less, and it was
    removed rather than kept as a second untravelled route to the same
    synthesis. Asserted rather than merely deleted so re-adding a REST TTS
    path is a deliberate decision that updates this test, not something
    that quietly reappears alongside the WS one.
    """

    def test_the_removed_rest_endpoint_is_gone(self, client: TestClient) -> None:
        response = client.post("/api/v1/voice/synthesize", json={"text": "hello there"})
        assert response.status_code == 404

    def test_transcribe_is_still_mounted_on_the_same_router(self, client: TestClient) -> None:
        # Guards against "the whole voice router vanished" passing the
        # test above for the wrong reason.
        response = client.post(
            "/api/v1/voice/transcribe",
            files={"audio": ("clip.webm", b"some audio bytes", "audio/webm")},
        )
        assert response.status_code == 200


@pytest.mark.integration
class TestRealAudioRoundTripThroughTheApp:
    """The acceptance-gate shape, through the REAL app wiring end to end —
    no fakes, real STT/TTS — proving the endpoints work against the actual
    VoiceManager, not just its fake's contract.

    Deliberately does NOT inject a ``voice_manager=`` — leaving it ``None``
    lets ``create_app`` construct AND registry-register the real one
    (pointed at the shared project model cache), which is what actually
    triggers its ``initialize()`` via ``registry.start_all()``. An
    explicitly-injected real instance would, like ``VectorStore``'s same
    pattern, need the caller to initialize it manually — unnecessary here.
    """

    @pytest.fixture
    def real_client(self) -> Iterator[TestClient]:
        app = create_app(
            providers={"gemini": FakeProvider(), "claude": FakeProvider()},  # type: ignore[dict-item]
            conversation_memory=InMemoryConversationMemory(),
        )
        with TestClient(app) as test_client:
            yield test_client

    def test_real_speech_transcribes_accurately_through_http(self, real_client: TestClient) -> None:
        audio = _speak("Testing the real voice pipeline.")
        transcribe = real_client.post(
            "/api/v1/voice/transcribe",
            files={"audio": ("clip.mp3", audio, "audio/mpeg")},
        )
        assert transcribe.status_code == 200
        transcript = transcribe.json()["data"]["transcript"].lower()
        assert "voice" in transcript or "pipeline" in transcript

    def test_garbage_audio_returns_a_clean_422_not_a_stack_trace(
        self, real_client: TestClient
    ) -> None:
        response = real_client.post(
            "/api/v1/voice/transcribe",
            files={"audio": ("bad.mp3", b"definitely not audio data 12345", "audio/mpeg")},
        )
        assert response.status_code == 422
        assert "Traceback" not in response.text

    def test_uzbek_round_trips_through_http_when_the_language_is_forced(
        self, real_client: TestClient
    ) -> None:
        """The full owner-facing path for Uzbek: real Uzbek speech in the
        Uzbek voice, transcribed with the SAME language=uz form field to
        force decoding, avoiding the unreliable auto-detect Phase 6.1's
        investigation found.
        """
        audio = _speak("Ha.", language="uz")
        transcribe = real_client.post(
            "/api/v1/voice/transcribe",
            files={"audio": ("clip.mp3", audio, "audio/mpeg")},
            data={"language": "uz"},
        )
        assert transcribe.status_code == 200
        body = transcribe.json()["data"]
        assert body["language"] == "uz"
        assert body["transcript"].strip().lower().rstrip("!.") == "ha"
