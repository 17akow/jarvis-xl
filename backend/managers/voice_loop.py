"""Always-on voice loop (Phase 9) — wake, acknowledge, listen, hand off.

**What replaced what.** Voice used to need a button: hold the mic control
(or Space) to talk, or toggle a Live session. The owner wanted neither.
This loop keeps one microphone open for the life of the process and runs a
small, explicit state machine over it:

    DORMANT -> ACKNOWLEDGED -> CAPTURING -> BUSY -> CAPTURING -> ... -> DORMANT

``DORMANT`` scores every frame for the wake word and does nothing else —
no audio leaves the machine in this state, which is the entire privacy
argument for leaving a microphone open. On "hey jarvis" it acknowledges
out loud, captures until the owner stops speaking, hands the audio off,
and returns to listening.

**Bare "jarvis" costs a second look, and that is why this loop keeps a
pre-roll buffer.** The wake model recognises the two-word phrase
unanimously and the bare name only for some speakers — for the rest it
scores its own wake word below the loudest false positive, so no
threshold can separate them (``wake_word.py`` carries the sweep). The
detector therefore reports a third answer, ``CANDIDATE``: too weak to act
on, strong enough to check. Checking means transcribing the word that was
just said — which only exists if something kept it, so every frame goes
into a short ring buffer on its way past. On a candidate the buffer is
handed to the injected ``verify`` callback, and the loop wakes only if the
name is really in there.

``verify`` is injected rather than called directly for the same reason
``on_command`` is: it keeps a speech-recognition model out of this file
and lets every test below drive the candidate path with a lambda.
``verify=None`` disables the second stage entirely, leaving the loop
behaving exactly as it did when only the phrase could wake it.

**A wake word opens a CONVERSATION, not a command.** After answering, the
loop returns to CAPTURING rather than DORMANT and waits out a follow-up
window with no wake word required — say the next thing and it is heard.
Only silence closes the conversation. Before this, every single sentence
cost a "hey jarvis" first, which is not how anyone talks to someone who
has just answered them; it made a capable assistant feel like a command
line with a microphone attached.

**Saying only the name is a first-class outcome, not a failure.** If the
owner says "jarvis" and nothing follows, capture ends empty and the loop
goes back to DORMANT having done exactly one thing: answered "I am here,
sir." That is the behaviour that was asked for, so the empty-capture path
is deliberate rather than an edge case that happens to work.

**This module owns audio, not conversation.** A captured command leaves
through the injected ``on_command`` callback; what happens next — STT, the
governed Agent, approvals, the spoken reply — is the SAME pipeline a typed
message goes through, wired up by the caller. Voice stays a transport,
which is the invariant ``voice_manager.py`` and ``live_voice.py`` already
state. Keeping the pipeline out of here is also what keeps this file
testable with a fake microphone and a callback that just records.

**Hardware sits behind ``AudioSource``** for the same reason
``live_voice.py`` has ``AudioIO``: every test below drives the real state
machine with scripted audio and no device, no permissions, no timing.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, Protocol

import numpy as np
import sounddevice as sd

from backend.managers.wake_word import (
    CHUNK_SAMPLES,
    SAMPLE_RATE,
    WakeSignal,
    WakeWordDetector,
)

logger = logging.getLogger(__name__)

#: How long the owner may stay silent after the acknowledgment before the
#: loop decides they only wanted to say the name. Long enough to draw
#: breath, short enough that "jarvis" alone feels answered, not hung.
_SILENCE_BEFORE_GIVING_UP_S = 2.5

#: Silence that ENDS a command once speech has actually started. Shorter,
#: because by then the loop knows a sentence is in progress and a long tail
#: just makes the assistant feel slow.
_SILENCE_ENDS_COMMAND_S = 1.2

#: How long the loop keeps listening after answering, with NO wake word
#: required, before it decides the conversation is over.
#:
#: This is the difference between an assistant and a command line. Without
#: it every single sentence costs a "hey jarvis" first, which is not how
#: anyone talks to someone who just answered them. Long enough to think of
#: the next thing and start saying it; short enough that a room left
#: talking to itself closes the window rather than treating the television
#: as a follow-up.
_FOLLOW_UP_WINDOW_S = 7.0

#: How often the barge-in watcher looks at the microphone while Jarvis is
#: answering. One frame is 80 ms, so this is "as fast as frames arrive" —
#: the timeout only exists so the watcher notices the work finishing in a
#: silent room, where no frame would ever arrive to wake it.
_BARGE_IN_POLL_S = 0.1

#: A hard ceiling so a stuck-open mic (or a television) can never stream an
#: unbounded clip into a paid transcription call.
_MAX_COMMAND_S = 15.0

#: Speech must exceed the measured room noise by this factor to count. A
#: RATIO rather than a fixed level: absolute thresholds are wrong the
#: moment the room, the mic gain, or the owner's distance changes, and this
#: microphone is meant to stay open all day across all of those.
_SPEECH_OVER_NOISE = 3.0

#: Floor under that ratio, so a silent room (noise ≈ 0) doesn't make every
#: rustle "speech". Measured: digital-ish silence sits under 60 RMS on this
#: machine, ordinary speech ran 150-2400.
_MIN_SPEECH_RMS = 120.0

_FRAMES_PER_SECOND = SAMPLE_RATE / CHUNK_SAMPLES

#: How much of the recent past to keep for confirming a candidate. The
#: score peaks at the END of the word, so the audio the verifier needs is
#: already behind us by the time it is asked for. Two seconds covers a
#: slowly-spoken name with room either side; keeping more would only give
#: the transcriber more neighbouring words to be confused by.
_PREROLL_FRAMES = 25  # ~2.0 s at 80 ms/frame


class VoiceState(StrEnum):
    """Where the loop is. A ``StrEnum`` because these values go straight out
    over the WS to the HUD as-is."""

    DORMANT = "dormant"
    ACKNOWLEDGED = "acknowledged"
    CAPTURING = "capturing"
    BUSY = "busy"


class AudioSource(Protocol):
    """A microphone, or something pretending to be one."""

    def start(self, loop: asyncio.AbstractEventLoop, sink: asyncio.Queue[np.ndarray]) -> None:
        """Begin delivering mono int16 frames of ``CHUNK_SAMPLES`` to ``sink``."""
        ...

    def stop(self) -> None: ...


OnCommand = Callable[[np.ndarray], Awaitable[None]]
OnState = Callable[[VoiceState], Awaitable[None]]
Speak = Callable[[str], Awaitable[None]]
#: Given the audio around a weak score, was Jarvis actually named?
Verify = Callable[[np.ndarray], Awaitable[bool]]
#: Cut the reply that is playing. Synchronous — see IVoice.stop_speaking.
StopSpeaking = Callable[[], None]


def _rms(frame: np.ndarray) -> float:
    if frame.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))


class VoiceLoop:
    """The state machine. Construct once, ``run()`` for the process's life."""

    def __init__(
        self,
        audio: AudioSource,
        *,
        on_command: OnCommand,
        speak: Speak,
        acknowledgement: str = "I am here, sir.",
        on_state: OnState | None = None,
        detector: WakeWordDetector | None = None,
        verify: Verify | None = None,
        stop_speaking: StopSpeaking | None = None,
    ) -> None:
        self._audio = audio
        self._on_command = on_command
        self._speak = speak
        self._acknowledgement = acknowledgement
        self._on_state = on_state
        self._detector = detector if detector is not None else WakeWordDetector()
        self._verify = verify
        self._stop_speaking = stop_speaking
        self._state = VoiceState.DORMANT
        #: Rolling estimate of the room, learned only while DORMANT (when
        #: nobody is deliberately talking to us).
        self._noise_rms = 0.0
        #: The last couple of seconds of audio, kept only so a weak score
        #: can be checked against the word that produced it. Bounded, so it
        #: is a window on the present rather than a recording.
        self._preroll: deque[np.ndarray] = deque(maxlen=_PREROLL_FRAMES)
        #: Candidates seen, and how many of those turned out to be real —
        #: the numbers that say whether the gate is set sensibly on THIS
        #: owner's voice and room, rather than on the synthesized sweep.
        self._candidates = 0
        self._candidates_confirmed = 0
        #: Commands handled since start. Compared against wake words, this
        #: says whether the follow-up window is actually being used or
        #: whether every sentence still costs a "hey jarvis".
        self._exchanges = 0
        #: Replies the owner talked over.
        self._interruptions = 0

    @property
    def state(self) -> VoiceState:
        return self._state

    async def run(self) -> None:
        """Listen until cancelled. Never raises for ordinary trouble — a
        failing turn returns the loop to DORMANT rather than killing the
        microphone, because a voice assistant that stops listening after
        one bad turn is worse than one that answers badly.
        """
        loop = asyncio.get_running_loop()
        frames: asyncio.Queue[np.ndarray] = asyncio.Queue()
        self._audio.start(loop, frames)
        logger.info("voice loop listening", extra={"event": "VoiceLoopStarted"})
        try:
            while True:
                frame = await frames.get()
                self._preroll.append(frame)
                signal = self._detector.feed(frame)
                if signal is WakeSignal.CERTAIN or (
                    signal is WakeSignal.CANDIDATE and await self._candidate_is_real()
                ):
                    await self._handle_turn(frames)
                else:
                    self._observe_noise(frame)
        except asyncio.CancelledError:
            logger.info("voice loop stopped", extra={"event": "VoiceLoopStopped"})
            raise
        finally:
            self._audio.stop()

    async def _candidate_is_real(self) -> bool:
        """Was the name actually said, or did the gate just twitch?

        Failure here is a "no", never an exception: the verifier is a
        speech model doing a hard job on two seconds of audio, and a bad
        moment for it must cost at most one missed wake — not the
        microphone. A missed wake is recoverable by saying "hey jarvis",
        which never depended on this path at all.
        """
        if self._verify is None or not self._preroll:
            return False
        self._candidates += 1
        audio = np.concatenate(list(self._preroll))
        try:
            confirmed = await self._verify(audio)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a bad check is a "no", not a crash
            logger.warning(
                "could not confirm a wake-word candidate",
                extra={"event": "WakeCandidateCheckFailed", "error": str(exc)},
            )
            return False
        if confirmed:
            self._candidates_confirmed += 1
            logger.info(
                "wake word confirmed by transcription",
                extra={
                    "event": "WakeCandidateConfirmed",
                    "score": round(self._detector.last_score, 4),
                },
            )
        return confirmed

    async def _watch_for_barge_in(
        self, work: Awaitable[None], frames: asyncio.Queue[np.ndarray]
    ) -> bool:
        """Run ``work`` while listening for the owner talking over it.

        **Interrupting takes the WAKE WORD, not any speech, and that is the
        design rather than a shortcut.** The microphone hears the speakers,
        so "stop when you hear a voice" would have the assistant interrupt
        itself on its own reply within a syllable — the loop already drops
        captured audio during the acknowledgement for exactly that reason,
        and nothing here does echo cancellation. The wake-word model is
        immune to that in a way a loudness threshold is not: Jarvis's own
        reply does not contain the phrase "hey jarvis", so a detection
        during playback really is somebody else.

        The score has to be CERTAIN. A candidate would send two seconds of
        the assistant's own voice to be transcribed, repeatedly, for the
        length of every reply.

        **The stop is repeated, not fired once**, because this wraps the
        whole turn — transcribe, think, then speak — and the owner may well
        cut in before there is any audio to cut. ``stop_speaking()`` is a
        no-op when nothing is playing, so a single early call would be
        swallowed and the reply would arrive anyway, seconds after being
        told not to. Repeating it until the work finishes costs nothing and
        removes the race.

        What it does NOT do is abandon the turn. The work is awaited to
        completion either way: it owns a playback thread, and it persists
        the exchange to the durable conversation. Cancelling it partway
        could leave a governed tool half-executed, which is a far worse
        outcome than a reply that stopped talking. So barging in silences
        Jarvis; it does not un-ask the question.

        Returns True if the owner cut in.
        """
        task = asyncio.ensure_future(work)
        if self._stop_speaking is None:
            await task
            return False

        interrupted = False
        try:
            while not task.done():
                if interrupted:
                    self._stop_speaking()
                try:
                    frame = await asyncio.wait_for(frames.get(), timeout=_BARGE_IN_POLL_S)
                except TimeoutError:
                    continue
                if not interrupted and self._detector.feed(frame) is WakeSignal.CERTAIN:
                    self._stop_speaking()
                    interrupted = True
                    self._interruptions += 1
                    logger.info(
                        "owner talked over the reply", extra={"event": "VoiceLoopBargeIn"}
                    )
        finally:
            await task
            # Our own voice has been going into the detector's rolling
            # window this whole time. Whatever is in there is not the room.
            self._detector.reset()
        return interrupted

    def _observe_noise(self, frame: np.ndarray) -> None:
        """Track the room's quiet level with a slow one-pole average, so a
        passing noise nudges it and a genuinely louder room moves it."""
        self._noise_rms = 0.98 * self._noise_rms + 0.02 * _rms(frame)

    @property
    def _speech_rms(self) -> float:
        return max(_MIN_SPEECH_RMS, self._noise_rms * _SPEECH_OVER_NOISE)

    async def _handle_turn(self, frames: asyncio.Queue[np.ndarray]) -> None:
        """One wake word, then as many exchanges as the owner wants.

        The wake word opens a CONVERSATION, not a single command. After
        each answer the loop goes straight back to capturing with a longer
        patience and no acknowledgement — say the next thing and it is
        heard. Silence closes the window and returns to DORMANT, where the
        wake word is required again.
        """
        try:
            await self._set_state(VoiceState.ACKNOWLEDGED)
            await self._speak(self._acknowledgement)
            # Anything captured WHILE acknowledging is our own voice coming
            # back through the speakers — drop it, or the assistant
            # transcribes itself.
            _drain(frames)

            exchanges = 0
            # The first wait is short: the owner has just said the name and
            # is either already speaking or said only the name. Later waits
            # are the follow-up window — waiting for someone to THINK of
            # the next thing, not to begin saying it.
            patience = _SILENCE_BEFORE_GIVING_UP_S
            while True:
                await self._set_state(VoiceState.CAPTURING)
                command = await self._capture(frames, patience=patience)

                if command.size == 0:
                    if exchanges == 0:
                        # Just the name. Already answered; nothing more.
                        logger.info(
                            "wake word with no command — acknowledgement only",
                            extra={"event": "VoiceLoopNameOnly"},
                        )
                    else:
                        logger.info(
                            "follow-up window closed",
                            extra={"event": "VoiceLoopConversationEnded", "exchanges": exchanges},
                        )
                    return

                await self._set_state(VoiceState.BUSY)
                interrupted = await self._watch_for_barge_in(self._on_command(command), frames)
                exchanges += 1
                self._exchanges += 1
                # Someone who just talked over the answer is already
                # mid-sentence with the next one, so go back to the short
                # patience — nobody who interrupts then sits thinking for
                # seven seconds.
                patience = _SILENCE_BEFORE_GIVING_UP_S if interrupted else _FOLLOW_UP_WINDOW_S
                # The reply just played out of the speakers and into the
                # microphone. Listening to a follow-up without dropping it
                # first would make the assistant answer itself, forever.
                _drain(frames)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad turn must not deafen the assistant
            logger.exception(
                "voice turn failed", extra={"event": "VoiceLoopTurnFailed", "error": str(exc)}
            )
        finally:
            # A fresh window for the next call: the reply that just played,
            # and the silence around it, must not colour the next score —
            # nor sit in the pre-roll waiting to be transcribed as if the
            # owner had said it.
            self._detector.reset()
            self._preroll.clear()
            _drain(frames)
            await self._set_state(VoiceState.DORMANT)

    async def _capture(
        self, frames: asyncio.Queue[np.ndarray], *, patience: float = _SILENCE_BEFORE_GIVING_UP_S
    ) -> np.ndarray:
        """Collect until the owner stops talking. Empty array if they never
        started.

        ``patience`` is how long to wait for speech to BEGIN — short when
        the owner has just said the wake word, a whole follow-up window
        when the loop is holding a conversation open. It does not affect
        how a started sentence ends; that is ``_SILENCE_ENDS_COMMAND_S``,
        and a sentence should not trail off more slowly just because the
        loop was willing to wait longer for it to start.
        """
        collected: list[np.ndarray] = []
        speech_started = False
        silent_frames = 0
        threshold = self._speech_rms

        # The ceiling covers the wait AND the sentence. Sizing it on
        # _MAX_COMMAND_S alone would let a long patience eat the budget, so
        # a follow-up that arrives late would be cut off mid-word.
        max_frames = int((patience + _MAX_COMMAND_S) * _FRAMES_PER_SECOND)

        for _ in range(max_frames):
            try:
                frame = await asyncio.wait_for(frames.get(), timeout=patience + 1.0)
            except TimeoutError:
                break

            if _rms(frame) >= threshold:
                speech_started = True
                silent_frames = 0
                collected.append(frame)
                continue

            silent_frames += 1
            if speech_started:
                collected.append(frame)  # keep the tail; trailing silence helps STT
                if silent_frames >= _SILENCE_ENDS_COMMAND_S * _FRAMES_PER_SECOND:
                    break
            elif silent_frames >= patience * _FRAMES_PER_SECOND:
                break

        if not speech_started:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(collected)

    async def _set_state(self, state: VoiceState) -> None:
        self._state = state
        if self._on_state is not None:
            await self._on_state(state)

    def status(self) -> dict[str, Any]:
        return {
            "state": self._state.value,
            "noise_rms": round(self._noise_rms, 1),
            "speech_threshold": round(self._speech_rms, 1),
            "exchanges": self._exchanges,
            "follow_up_window_s": _FOLLOW_UP_WINDOW_S,
            "interruptions": self._interruptions,
            "barge_in": "on" if self._stop_speaking is not None else "off",
            "wake_word": {
                **self._detector.status(),
                "verification": "on" if self._verify is not None else "off",
                "candidates": self._candidates,
                "candidates_confirmed": self._candidates_confirmed,
            },
        }


def _drain(queue: asyncio.Queue[np.ndarray]) -> None:
    while not queue.empty():
        queue.get_nowait()


class SoundDeviceMicrophone:
    """The real microphone — the only hardware-touching class here.

    Mirrors ``SoundDeviceAudioIO.start_capture`` in ``live_voice.py``: a
    PortAudio callback on its own thread, bridged onto the event loop with
    ``call_soon_threadsafe``. The blocksize is fixed at the wake-word
    model's frame so no re-chunking is needed between here and the detector.
    """

    def __init__(self) -> None:
        self._stream: sd.InputStream | None = None
        self._silent_frames = 0
        self._warned_silent = False

    def start(self, loop: asyncio.AbstractEventLoop, sink: asyncio.Queue[np.ndarray]) -> None:
        def callback(indata: np.ndarray, frames: int, time_info: object, status: object) -> None:
            if status:
                logger.warning(
                    "mic input status", extra={"event": "VoiceLoopMicStatus", "status": str(status)}
                )
            frame = indata.reshape(-1).astype(np.int16, copy=True)
            self._warn_if_permanently_silent(frame)
            loop.call_soon_threadsafe(sink.put_nowait, frame)

        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=CHUNK_SAMPLES,
            callback=callback,
        )
        self._stream.start()
        logger.info("microphone started", extra={"event": "VoiceLoopMicStarted"})

    def _warn_if_permanently_silent(self, frame: np.ndarray) -> None:
        """Say so when the microphone is delivering nothing but zeros.

        macOS grants microphone access silently and DENIES it silently too:
        the stream opens, callbacks arrive on schedule, and every sample is
        zero. That is indistinguishable from a quiet room unless something
        looks, and it cost a long debugging detour once already — the
        existing "audio IS reaching the process" log could not tell silence
        from sound. Ten seconds of exact zeros is not a quiet room.
        """
        if np.any(frame):
            self._silent_frames = 0
            return
        self._silent_frames += 1
        if self._silent_frames == int(10 * _FRAMES_PER_SECOND) and not self._warned_silent:
            self._warned_silent = True
            logger.error(
                "microphone has delivered only silence for 10s — macOS microphone "
                "permission is most likely denied for this process",
                extra={"event": "VoiceLoopMicSilent"},
            )

    def stop(self) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
            logger.info("microphone stopped", extra={"event": "VoiceLoopMicStopped"})
