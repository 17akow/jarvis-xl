"""The always-on voice assistant, assembled (Phase 11).

``voice_loop.py`` produces captured commands and knows nothing about what
happens to them; this module is the wiring that makes one a conversation:
transcribe -> the SAME governed Agent a typed message goes through -> speak
the reply. Keeping the assembly here rather than inside the loop is what
lets the loop be tested with a fake microphone and a callback that just
records.

**Process-wide, not per-connection.** There is one microphone, so there is
one loop, started with the app and stopped with it. That is a real
departure from every other voice path in this codebase, which hung off a
WebSocket: the owner wants to talk to Jarvis without opening anything, so
the assistant cannot wait to be connected to.

**Approval when nobody is watching.** An L2/L3 tool still needs the owner's
explicit yes, and that prompt lives on a WebSocket. Spoken commands can
arrive with no client connected at all — so with no way to ask, this denies.
That is the same fail-secure rule ``backend/api/approval.py`` already
applies to a timeout or a malformed answer, extended to "there was nobody
to ask": voice must never become a way to perform an action that could not
have been approved.

**Language is remembered, not guessed.** "Always speak Uzbek" persists via
the Memory Manager, so it survives restarts, and it decides two things at
once: which engine transcribes (only Uzbek needs the cloud ear) and which
language the reply is pronounced in.

**Confirming a bare "jarvis" is a LOCAL question, deliberately.** The wake
model cannot separate the bare name from ordinary speech for every voice
(``backend/managers/wake_word.py`` has the measurements), so a weak score
is confirmed here by transcribing the two seconds the loop kept. That
check is pinned to the local engine — ``language=None``, never the
remembered preference — for two reasons that point the same way. It must
not send a candidate to a cloud transcriber, because "audio only leaves
this machine after the wake word fires" is the whole privacy argument for
an always-on microphone and a candidate is by definition not yet a wake.
And an English name is what is being listened for, so forcing the Uzbek
path would be the wrong ear for the job even if it cost nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import io
import logging
import re
import wave
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel

from backend.agents import AgentOrchestrator
from backend.api.ws_protocol import (
    AudioLevelData,
    AudioLevelMessage,
    LiveStateData,
    LiveStateMessage,
    LiveTranscriptData,
    LiveTranscriptMessage,
)
from backend.core.interfaces import (
    IConversationStore,
    ILLMProvider,
    IMemory,
    IVoice,
    ToolApprovalRequest,
)
from backend.managers.voice_loop import SoundDeviceMicrophone, VoiceLoop, VoiceState
from backend.managers.wake_word import SAMPLE_RATE
from backend.services.budget import BudgetGuard
from backend.services.voice_broadcast import VoiceBroadcast

logger = logging.getLogger(__name__)

#: Where the owner's spoken language preference is kept. A fixed subject so
#: the loop can read it back deterministically — the agent is told to store
#: it here when the owner states one (see backend/core/persona.py).
LANGUAGE_PREFERENCE_SUBJECT = "voice language"

#: What Jarvis says when called. Deliberately the same words every time:
#: it is an acknowledgement, not a contribution, and a varying one would
#: invite listening to it instead of talking over it.
_ACKNOWLEDGEMENT = "I am here, sir."

#: Spoken turns share the durable conversation with typed ones, so asking
#: by voice and following up by text is one thread rather than two.
VOICE_SESSION_ID = "voice"

#: Told to the decoder before it transcribes a wake-word candidate.
#:
#: The ``tiny`` model has no reason to predict a proper noun it has never
#: been given, and unprompted it lands NEAR the name far more often than on
#: it — measured on two seconds of a bare spoken "jarvis": "Javas.",
#: "Jarm Ves.", "John Ves.", "Charvis.". Naming the word it is listening
#: for took that from 2/8 voices to 8/8, and to 12/12 over a wider sweep.
#:
#: It is not free, and the cost is the reason for ``_MAX_WORDS`` below: a
#: prompted decoder also reads the name into audio that merely rhymes with
#: it. Measured false readings — "java and python" -> "Jarvis and Python.",
#: "harvest the service records" -> "Harvis the Service Records." Both are
#: sentences, and that is what gives them away.
_WAKE_VERIFY_PROMPT = "Jarvis."

#: Decode as English regardless of the owner's remembered language. An
#: English name is what is being listened for; and because this value is
#: not "uz" it also keeps the check on the local engine, which is the rule
#: this module's docstring sets out.
_WAKE_VERIFY_LANGUAGE = "en"

#: The name being listened for, how far a transcript may stray from it, and
#: how much else may be in the window.
#:
#: **Fuzzy, because the transcript is rough.** Requiring the exact spelling
#: would throw away the near-misses this path exists to catch. 0.75 is where
#: the two populations separate, measured against the words the wake model
#: itself confuses. In: jarvis 1.00, jarviss 0.92, javis 0.91,
#: jervis/garvis/harvis 0.83, charvis 0.77. Out: harvest 0.62, java 0.60,
#: javascript 0.50, service 0.46. Nothing sits between 0.62 and 0.77, so the
#: cut is in a gap rather than on a slope. Tokens under five letters are
#: excluded outright — the ratio stops discriminating there, and "java"
#: would otherwise be one bad transcript away from waking us.
#:
#: **Alone, because the prompt is persuasive.** Fuzzy matching a prompted
#: decoder would be too loose on its own; what makes it safe is that the
#: name has to be nearly the whole window. That is not an arbitrary extra
#: hurdle, it is the same fact the trigger is built on: a candidate is
#: reported when the wake score FALLS, which is to say when the speaker
#: stopped — and someone who addresses an assistant by name then pauses.
#: The false readings above are sentences (3 and 4 words); a real bare name
#: is one. Measured over six voices x two rates plus thirteen adversarial
#: controls — every confusable word said ALONE, plus silence and noise —
#: this pair woke 12/12 and false-woke 0/13.
_WAKE_NAME = "jarvis"
_NAME_SIMILARITY = 0.75
_MIN_TOKEN_LENGTH = 5
_MAX_WORDS = 2
_WORDS = re.compile(r"[a-z']+")


def _names_jarvis(transcript: str) -> bool:
    """True when a transcript is the assistant's name and little else.

    Both halves matter and neither works alone — see ``_MAX_WORDS``.
    """
    words = _WORDS.findall(transcript.lower())
    if not words or len(words) > _MAX_WORDS:
        return False
    return any(
        len(word) >= _MIN_TOKEN_LENGTH
        and difflib.SequenceMatcher(None, word, _WAKE_NAME).ratio() >= _NAME_SIMILARITY
        for word in (w.strip("'") for w in words)
    )

#: The loop's states, expressed in the vocabulary the HUD already speaks.
#: Reusing ``live_state`` rather than inventing a parallel message means the
#: HUD's status line and central visualization light up for the wake word
#: with no new client-side concepts — "waiting to be spoken to" and
#: "waiting to be spoken to inside a Live session" are the same thing to
#: someone looking at the screen.
_HUD_STATE: dict[VoiceState, Literal["listening", "thinking", "speaking", "ended"]] = {
    VoiceState.DORMANT: "ended",
    VoiceState.ACKNOWLEDGED: "speaking",
    VoiceState.CAPTURING: "listening",
    VoiceState.BUSY: "thinking",
}


def _to_wav(pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw mono int16 samples in a WAV container.

    Both transcription engines take a container rather than bare samples,
    and WAV is the one that needs no encoder — the captured audio is
    already exactly what goes inside it.
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(pcm.tobytes())
    return buf.getvalue()


class VoiceService:
    """Owns the always-on loop and connects it to the governed pipeline."""

    def __init__(
        self,
        *,
        voice: IVoice,
        orchestrator: AgentOrchestrator,
        providers: dict[str, ILLMProvider],
        budgets: dict[str, BudgetGuard],
        conversation: IConversationStore,
        memory: IMemory | None = None,
        broadcast: VoiceBroadcast | None = None,
        provider_name: str,
    ) -> None:
        self._voice = voice
        self._orchestrator = orchestrator
        self._providers = providers
        self._budgets = budgets
        self._conversation = conversation
        self._memory = memory
        self._broadcast = broadcast
        self._provider_name = provider_name
        self._task: asyncio.Task[None] | None = None
        self._loop = VoiceLoop(
            SoundDeviceMicrophone(),
            on_command=self._handle_command,
            speak=self._speak,
            acknowledgement=_ACKNOWLEDGEMENT,
            on_state=self._on_state,
            verify=self._was_the_name_spoken,
            stop_speaking=self._voice.stop_speaking,
        )

    async def start(self) -> None:
        """Open the microphone and start listening. Failure here is logged,
        never fatal: a machine with no microphone (or no permission) must
        still run the typed assistant."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())
        logger.info("voice service started", extra={"event": "VoiceServiceStarted"})

    async def _run(self) -> None:
        try:
            await self._loop.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never take the app down
            logger.exception(
                "voice service stopped unexpectedly",
                extra={"event": "VoiceServiceFailed", "error": str(exc)},
            )

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        logger.info("voice service stopped", extra={"event": "VoiceServiceStopped"})

    async def status(self) -> dict[str, Any]:
        return {"running": self._task is not None and not self._task.done(), **self._loop.status()}

    # ------------------------------------------------------------------
    # The turn
    # ------------------------------------------------------------------

    async def _was_the_name_spoken(self, pcm: np.ndarray) -> bool:
        """Second stage of wake detection: did those two seconds contain
        "jarvis"?

        Called only when the wake model scored a frame too low to act on
        and too high to ignore — a couple of times per minute of solid
        talking, near never in a quiet room — so the cost of a short local
        transcription (~0.15-0.25s, measured) buys back the bare name the
        model alone cannot hear.

        The decoder is told the word it is listening for, which is what
        makes this work at all, and the answer is then held to a standard
        strict enough to survive being told: see ``_WAKE_VERIFY_PROMPT``
        and ``_MAX_WORDS``. Decoding as English also keeps the whole check
        on the local engine — the module docstring says why that is a rule
        here rather than a default.
        """
        result = await self._voice.transcribe(
            _to_wav(pcm),
            language=_WAKE_VERIFY_LANGUAGE,
            prompt=_WAKE_VERIFY_PROMPT,
        )
        heard = result.text.strip()
        confirmed = _names_jarvis(heard)
        logger.debug(
            "wake candidate transcribed",
            extra={
                "event": "WakeCandidateTranscribed",
                "confirmed": confirmed,
                # The transcript is two seconds of the owner's own room. It
                # is the only thing that explains a wake that should not
                # have happened, so it is logged — at debug, where the rest
                # of this file's audio-adjacent detail already lives.
                "heard": heard,
            },
        )
        return confirmed

    async def _handle_command(self, pcm: np.ndarray) -> None:
        language = await self._preferred_language()
        result = await self._voice.transcribe(_to_wav(pcm), language=language)
        said = result.text.strip()
        if not said:
            # Captured sound that turned out not to be speech. Saying
            # something here would make every passing noise a conversation.
            logger.info("voice command was not speech", extra={"event": "VoiceCommandEmpty"})
            return

        logger.info(
            "voice command transcribed",
            extra={"event": "VoiceCommandTranscribed", "language": result.language},
        )
        await self._show(said, is_user=True)

        provider = self._providers[self._provider_name]
        outcome = await self._orchestrator.run_turn(
            user_message=said,
            history=await self._conversation.get_history(VOICE_SESSION_ID),
            provider=provider,
            budget=self._budgets[self._provider_name],
            approval_callback=self._deny_without_a_way_to_ask,
            # This answer will be HEARD, not read. It wants to be short
            # enough to listen to, and it must not claim an action it did
            # not take through a tool — a spoken claim leaves no envelope
            # on screen for the owner to check it against. Same governance
            # either way; only the persona differs.
            spoken=True,
            language=language,
        )
        reply = (outcome.text or "").strip()
        await self._conversation.append_turn(VOICE_SESSION_ID, "user", said)
        if reply:
            await self._conversation.append_turn(VOICE_SESSION_ID, "assistant", reply)
            await self._show(reply, is_user=False)
            await self._speak(reply)

    async def _deny_without_a_way_to_ask(self, request: ToolApprovalRequest) -> bool:
        """Deny — there is no connected surface to ask on.

        A spoken command can arrive with nothing attached to the backend, so
        an approval prompt has nowhere to appear. Denying matches the
        existing rule that a timeout or an unparseable answer is a denial:
        the absence of a yes is never a yes. The owner sees the refusal
        because the model explains it in the spoken reply.
        """
        logger.info(
            "tool approval denied — no connected client to ask",
            extra={
                "event": "VoiceApprovalDeniedNoClient",
                "tool": request.tool,
                "operation": request.operation,
            },
        )
        return False

    async def _preferred_language(self) -> str | None:
        """The owner's remembered spoken language, or None to auto-detect.

        Read fresh each turn rather than cached at startup: "from now on
        speak Uzbek" has to take effect on the NEXT thing said, not the next
        restart.
        """
        if self._memory is None:
            return None
        try:
            facts = await self._memory.recall(subject=LANGUAGE_PREFERENCE_SUBJECT, limit=1)
        except Exception as exc:  # noqa: BLE001 - a preference is never worth a failed turn
            logger.warning(
                "could not read the language preference; continuing with auto-detect",
                extra={"event": "VoiceLanguagePreferenceUnavailable", "error": str(exc)},
            )
            return None
        if not facts:
            return None
        value = facts[0].value.strip().lower()
        return value or None

    async def _speak(self, text: str) -> None:
        language = await self._preferred_language()
        try:
            async for levels in self._voice.speak_and_play(text, language=language):
                # The same amplitude stream Phase 7.1 already drives the
                # HUD's visualization with — so a spoken reply animates
                # identically whether it was asked for by voice or typed.
                await self._publish(AudioLevelMessage(data=AudioLevelData(levels=levels)))
        except Exception as exc:  # noqa: BLE001 - a silent reply beats a dead assistant
            logger.warning(
                "could not speak the reply", extra={"event": "VoiceSpeakFailed", "error": str(exc)}
            )

    async def _on_state(self, state: VoiceState) -> None:
        logger.info("voice state", extra={"event": "VoiceStateChanged", "state": state.value})
        await self._publish(LiveStateMessage(data=LiveStateData(state=_HUD_STATE[state])))

    async def _publish(self, message: BaseModel) -> None:
        if self._broadcast is not None:
            await self._broadcast.publish(message)

    async def _show(self, text: str, *, is_user: bool) -> None:
        """Put a spoken turn in the HUD's conversation, so what was said out
        loud reads back the same as what was typed."""
        await self._publish(
            LiveTranscriptMessage(data=LiveTranscriptData(text=text, is_user=is_user))
        )
