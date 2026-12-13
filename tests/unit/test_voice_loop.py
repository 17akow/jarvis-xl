"""The always-on voice loop (Phase 9).

Every test here drives the REAL state machine with a scripted microphone
and a stub detector — no device, no permission, no timing. That is the
whole point of ``AudioSource`` and of keeping the wake-word engine in a
separate module: the interesting behaviour (acknowledge, capture, hand
off, recover) is exercised without any of the hardware that made this
feature hard to build in the first place.

The wake word ITSELF is tested against real speech in
``test_wake_word.py``; here it is stubbed so the tests can say precisely
when it fires.
"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest

from backend.managers.voice_loop import (
    VoiceLoop,
    VoiceState,
)
from backend.managers.wake_word import CHUNK_SAMPLES, WakeSignal

LOUD = 3000
QUIET = 5


def _frame(level: int) -> np.ndarray:
    """One frame at a given amplitude. Alternating sign so RMS matches the
    level rather than averaging to zero."""
    frame = np.full(CHUNK_SAMPLES, level, dtype=np.int16)
    frame[1::2] = -level
    return frame


class ScriptedMicrophone:
    """Plays a fixed list of frames, then goes quiet (a real mic never ends
    — the loop is cancelled, not run out of audio).

    Frames are delivered ONE AT A TIME on a schedule rather than dumped
    into the queue up front. That is not fussiness: the loop deliberately
    drops whatever arrives while it is speaking, so that it never
    transcribes its own acknowledgement echoing back off the speakers. A
    fake that delivers a whole conversation instantly would have all of it
    discarded by that drain, and the test would be measuring an artefact of
    the fake instead of the behaviour.
    """

    INTERVAL_S = 0.004

    def __init__(self, frames: list[np.ndarray]) -> None:
        self._frames = frames
        self._task: asyncio.Task[None] | None = None
        self.stopped = False

    def start(self, loop: asyncio.AbstractEventLoop, sink: asyncio.Queue[np.ndarray]) -> None:
        async def pump() -> None:
            for frame in self._frames:
                sink.put_nowait(frame)
                await asyncio.sleep(self.INTERVAL_S)

        self._task = loop.create_task(pump())

    def stop(self) -> None:
        self.stopped = True
        if self._task is not None:
            self._task.cancel()


class FiresOnceDetector:
    """Fires on the Nth frame, never again — stands in for the real model.

    ``signal`` chooses WHICH answer it gives: ``CERTAIN`` is the phrase and
    wakes on its own, ``CANDIDATE`` is the bare name and only wakes if the
    injected verifier agrees.
    """

    def __init__(self, fire_at: int = 0, signal: WakeSignal = WakeSignal.CERTAIN) -> None:
        self._fire_at = fire_at
        self._signal = signal
        self._seen = 0
        self.resets = 0
        self.last_score = 0.0

    def feed(self, pcm: np.ndarray) -> WakeSignal:
        fired = self._seen == self._fire_at
        self._seen += 1
        return self._signal if fired else WakeSignal.NONE

    def reset(self) -> None:
        self.resets += 1

    def status(self) -> dict[str, object]:
        return {"model": "stub", "threshold": 0.5, "framework": "stub"}


async def _run_briefly(loop_obj: VoiceLoop, seconds: float = 1.5) -> None:
    """Run the loop, then cancel it the way a shutdown would."""
    task = asyncio.create_task(loop_obj.run())
    await asyncio.sleep(seconds)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _build(
    frames: list[np.ndarray], **kwargs: object
) -> tuple[VoiceLoop, ScriptedMicrophone, list[np.ndarray], list[str], list[VoiceState]]:
    mic = ScriptedMicrophone(frames)
    commands: list[np.ndarray] = []
    spoken: list[str] = []
    states: list[VoiceState] = []

    async def on_command(pcm: np.ndarray) -> None:
        commands.append(pcm)

    async def speak(text: str) -> None:
        spoken.append(text)

    async def on_state(state: VoiceState) -> None:
        states.append(state)

    voice_loop = VoiceLoop(
        mic,
        on_command=on_command,
        speak=speak,
        on_state=on_state,
        detector=FiresOnceDetector(),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )
    return voice_loop, mic, commands, spoken, states


class TestWakeThenCommand:
    async def test_a_command_after_the_wake_word_is_handed_off(self) -> None:
        # wake frame, then speech, then enough silence to end the turn.
        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30
        voice_loop, _, commands, spoken, _ = _build(frames)
        await _run_briefly(voice_loop)

        assert spoken == ["I am here, sir."]
        assert len(commands) == 1
        assert commands[0].size > 0

    async def test_the_acknowledgement_comes_before_capture(self) -> None:
        """Order matters: the owner needs to hear that Jarvis is listening
        BEFORE they start speaking, or they talk over dead air."""
        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30
        voice_loop, _, _, spoken, states = _build(frames)
        await _run_briefly(voice_loop)

        assert states[: states.index(VoiceState.CAPTURING)] == [VoiceState.ACKNOWLEDGED]
        assert spoken  # and it actually spoke

    async def test_the_loop_returns_to_dormant_after_a_turn(self) -> None:
        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30
        voice_loop, _, _, _, states = _build(frames)
        await _run_briefly(voice_loop)

        assert states[-1] == VoiceState.DORMANT
        assert voice_loop.state == VoiceState.DORMANT


class TestNameOnly:
    async def test_saying_only_the_name_acknowledges_and_nothing_more(self) -> None:
        """The owner's stated behaviour: say "jarvis", hear "I am here,
        sir", and that is the whole interaction. No transcription call, no
        agent turn — an empty capture is a real outcome, not a failure.
        """
        frames = [_frame(QUIET)] * 60  # wake fires on frame 0; nobody speaks after
        voice_loop, _, commands, spoken, states = _build(frames)
        await _run_briefly(voice_loop, seconds=4.0)

        assert spoken == ["I am here, sir."]
        assert commands == []
        assert VoiceState.BUSY not in states
        assert voice_loop.state == VoiceState.DORMANT


class TestTheConversationStaysOpen:
    """A wake word opens a conversation, not a single command.

    Before this, every sentence cost a "hey jarvis" first. These pin the
    behaviour that replaced it: keep answering until silence, then close.
    """

    async def test_a_second_command_needs_no_second_wake_word(self) -> None:
        # One wake word, then TWO separated bursts of speech. The stub
        # detector fires exactly once, so if the second burst is handled it
        # can only have come through the follow-up window.
        frames = (
            [_frame(QUIET)]
            + [_frame(LOUD)] * 12
            + [_frame(QUIET)] * 20  # ends the first command
            + [_frame(LOUD)] * 12  # the follow-up, with no wake word
            + [_frame(QUIET)] * 20
        )
        voice_loop, _, commands, spoken, _ = _build(frames)
        await _run_briefly(voice_loop, seconds=8.0)

        assert len(commands) == 2, "the follow-up was not heard"
        # And it was NOT re-acknowledged: "I am here, sir" belongs to being
        # summoned, not to every sentence in a conversation.
        assert spoken == ["I am here, sir."]

    async def test_silence_closes_the_conversation(self) -> None:
        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 120
        voice_loop, _, commands, _, states = _build(frames)
        await _run_briefly(voice_loop, seconds=11.0)

        assert len(commands) == 1
        assert voice_loop.state == VoiceState.DORMANT
        assert states[-1] == VoiceState.DORMANT

    async def test_the_window_is_longer_than_the_first_wait(self) -> None:
        """Someone who has just been answered is thinking about their next
        sentence; someone who just said the wake word is already saying it.
        Waiting the same short time for both is what makes an assistant
        feel like it hangs up on you."""
        from backend.managers.voice_loop import (
            _FOLLOW_UP_WINDOW_S,
            _SILENCE_BEFORE_GIVING_UP_S,
        )

        assert _FOLLOW_UP_WINDOW_S > _SILENCE_BEFORE_GIVING_UP_S

    async def test_status_counts_exchanges(self) -> None:
        frames = (
            [_frame(QUIET)]
            + [_frame(LOUD)] * 12
            + [_frame(QUIET)] * 20
            + [_frame(LOUD)] * 12
            + [_frame(QUIET)] * 20
        )
        voice_loop, *_ = _build(frames)
        await _run_briefly(voice_loop, seconds=8.0)
        assert voice_loop.status()["exchanges"] == 2


class TestTalkingOverTheReply:
    """Barge-in. The owner says the wake word while Jarvis is answering,
    and Jarvis stops.

    The wake word specifically, not any speech: the microphone hears the
    speakers, so a loudness rule would make every reply interrupt itself
    within a syllable. See ``_watch_for_barge_in``.
    """

    def _interruptible(
        self, *, fire_during_reply: bool
    ) -> tuple[VoiceLoop, list[str], dict[str, int]]:
        """A loop whose reply takes long enough to be talked over."""
        # Wake on frame 0; while the reply is in flight the detector is fed
        # the frames still arriving, and fires again if asked to.
        detector = FiresOnceDetector(fire_at=0)
        counters = {"stops": 0}
        spoken: list[str] = []

        async def slow_command(pcm: np.ndarray) -> None:
            spoken.append("reply")
            await asyncio.sleep(0.6)  # the reply "playing"

        async def speak(text: str) -> None:
            spoken.append(text)

        def stop_speaking() -> None:
            counters["stops"] += 1

        if fire_during_reply:
            # Fire once at wake, then again a few frames into the reply.
            detector = _FiresTwiceDetector(first=0, second=6)

        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 60
        voice_loop = VoiceLoop(
            ScriptedMicrophone(frames),
            on_command=slow_command,
            speak=speak,
            detector=detector,  # type: ignore[arg-type]
            stop_speaking=stop_speaking,
        )
        return voice_loop, spoken, counters

    async def test_the_wake_word_during_a_reply_stops_it(self) -> None:
        voice_loop, _, counters = self._interruptible(fire_during_reply=True)
        await _run_briefly(voice_loop, seconds=3.0)
        assert counters["stops"] >= 1
        assert voice_loop.status()["interruptions"] == 1

    async def test_an_uninterrupted_reply_is_never_stopped(self) -> None:
        voice_loop, _, counters = self._interruptible(fire_during_reply=False)
        await _run_briefly(voice_loop, seconds=3.0)
        assert counters["stops"] == 0
        assert voice_loop.status()["interruptions"] == 0

    async def test_the_stop_repeats_until_the_turn_finishes(self) -> None:
        """The watcher wraps transcribe-think-speak, so the owner can cut in
        BEFORE there is any audio to cut. stop_speaking() is a no-op when
        nothing is playing, so firing once would be swallowed and the reply
        would arrive anyway, seconds after being told not to."""
        voice_loop, _, counters = self._interruptible(fire_during_reply=True)
        await _run_briefly(voice_loop, seconds=3.0)
        assert counters["stops"] > 1, "a single stop races the start of playback"

    async def test_without_a_stop_hook_the_turn_runs_normally(self) -> None:
        """barge-in is injected, so a caller with no way to stop audio gets
        the old behaviour rather than a crash."""
        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30
        voice_loop, _, commands, _, _ = _build(frames)
        await _run_briefly(voice_loop)
        assert len(commands) == 1
        assert voice_loop.status()["barge_in"] == "off"


class _FiresTwiceDetector:
    """Fires CERTAIN on two specific frames — the wake, then the barge-in."""

    def __init__(self, first: int, second: int) -> None:
        self._at = {first, second}
        self._seen = 0
        self.resets = 0
        self.last_score = 0.0

    def feed(self, pcm: np.ndarray) -> WakeSignal:
        fired = self._seen in self._at
        self._seen += 1
        return WakeSignal.CERTAIN if fired else WakeSignal.NONE

    def reset(self) -> None:
        self.resets += 1

    def status(self) -> dict[str, object]:
        return {"model": "stub", "threshold": 0.5, "framework": "stub"}


class TestRecovery:
    async def test_a_failing_turn_does_not_stop_the_microphone(self) -> None:
        """A voice assistant that goes deaf after one bad turn is worse
        than one that answers badly, so the turn is contained."""
        mic = ScriptedMicrophone([_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30)
        states: list[VoiceState] = []

        async def exploding_command(pcm: np.ndarray) -> None:
            raise RuntimeError("transcription exploded")

        async def speak(text: str) -> None:
            return None

        async def on_state(state: VoiceState) -> None:
            states.append(state)

        voice_loop = VoiceLoop(
            mic,
            on_command=exploding_command,
            speak=speak,
            on_state=on_state,
            detector=FiresOnceDetector(),  # type: ignore[arg-type]
        )
        await _run_briefly(voice_loop)

        # Back to listening rather than stuck in BUSY or dead: _run_briefly
        # only succeeds if the loop was still running to be cancelled, and
        # the final state proves it recovered rather than wedged.
        assert states[-1] == VoiceState.DORMANT
        assert states.count(VoiceState.BUSY) == 1  # it did attempt the turn

    async def test_the_detector_is_reset_between_turns(self) -> None:
        """The reply that just played — and the silence around it — must
        not colour the next wake-word score."""
        frames = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30
        voice_loop, _, _, _, _ = _build(frames)
        detector = voice_loop._detector  # noqa: SLF001 - asserting an internal contract
        await _run_briefly(voice_loop)
        assert detector.resets >= 1  # type: ignore[attr-defined]

    async def test_the_microphone_is_released_on_shutdown(self) -> None:
        voice_loop, mic, _, _, _ = _build([_frame(QUIET)] * 5)
        await _run_briefly(voice_loop, seconds=0.3)
        assert mic.stopped


class TestNoiseHandling:
    async def test_a_loud_room_raises_the_speech_threshold(self) -> None:
        """The threshold is a ratio over measured room noise, not a fixed
        level — a fixed one is wrong the moment the room, the mic gain, or
        the owner's distance changes, and this mic stays open all day.
        """
        quiet_loop, *_ = _build([_frame(QUIET)] * 40)
        await _run_briefly(quiet_loop, seconds=0.3)
        quiet_threshold = quiet_loop.status()["speech_threshold"]

        # A loop that never wakes, fed a persistently noisy room.
        mic = ScriptedMicrophone([_frame(600)] * 200)

        async def _noop_command(pcm: np.ndarray) -> None: ...
        async def _noop_speak(text: str) -> None: ...

        noisy_loop = VoiceLoop(
            mic,
            on_command=_noop_command,
            speak=_noop_speak,
            detector=FiresOnceDetector(fire_at=10_000),  # type: ignore[arg-type]
        )
        await _run_briefly(noisy_loop, seconds=0.5)

        assert noisy_loop.status()["speech_threshold"] > quiet_threshold

    async def test_status_reports_something_useful(self) -> None:
        voice_loop, *_ = _build([_frame(QUIET)] * 5)
        status = voice_loop.status()
        assert status["state"] == VoiceState.DORMANT.value
        assert "wake_word" in status


class TestCandidateVerification:
    """The second stage: a score too weak to act on, checked against what
    was actually said.

    This is the path that makes a bare "jarvis" work at all for the voices
    the wake model scores below its own false positives — see the sweep in
    ``backend/managers/wake_word.py``.
    """

    def _candidate_loop(
        self, verify: object, frames: list[np.ndarray] | None = None
    ) -> tuple[VoiceLoop, list[str], list[np.ndarray]]:
        wake_then_speak = [_frame(QUIET)] + [_frame(LOUD)] * 12 + [_frame(QUIET)] * 30
        mic = ScriptedMicrophone(frames or wake_then_speak)
        spoken: list[str] = []
        seen: list[np.ndarray] = []

        async def on_command(pcm: np.ndarray) -> None:
            seen.append(pcm)

        async def speak(text: str) -> None:
            spoken.append(text)

        voice_loop = VoiceLoop(
            mic,
            on_command=on_command,
            speak=speak,
            detector=FiresOnceDetector(signal=WakeSignal.CANDIDATE),  # type: ignore[arg-type]
            verify=verify,  # type: ignore[arg-type]
        )
        return voice_loop, spoken, seen

    async def test_a_confirmed_candidate_wakes_the_assistant(self) -> None:
        async def confirms(pcm: np.ndarray) -> bool:
            return True

        voice_loop, spoken, _ = self._candidate_loop(confirms)
        await _run_briefly(voice_loop)
        assert spoken == ["I am here, sir."]

    async def test_a_rejected_candidate_stays_silent(self) -> None:
        """The whole point of the gate being low is that most crossings are
        NOT the wake word. A rejection must be completely inert."""

        async def rejects(pcm: np.ndarray) -> bool:
            return False

        voice_loop, spoken, commands = self._candidate_loop(rejects)
        await _run_briefly(voice_loop)
        assert spoken == []
        assert commands == []
        assert voice_loop.state == VoiceState.DORMANT

    async def test_the_verifier_receives_the_audio_that_preceded_the_score(self) -> None:
        """The score peaks at the END of the word, so the word itself is
        already in the past. Handing the verifier only the current frame
        would hand it the silence after the name."""
        received: list[np.ndarray] = []

        async def records(pcm: np.ndarray) -> bool:
            received.append(pcm)
            return False

        # Fire on the 4th frame, so there is a real past to hand over.
        mic = ScriptedMicrophone([_frame(LOUD)] * 10)

        async def _noop_command(pcm: np.ndarray) -> None: ...
        async def _noop_speak(text: str) -> None: ...

        voice_loop = VoiceLoop(
            mic,
            on_command=_noop_command,
            speak=_noop_speak,
            detector=FiresOnceDetector(fire_at=3, signal=WakeSignal.CANDIDATE),  # type: ignore[arg-type]
            verify=records,  # type: ignore[arg-type]
        )
        await _run_briefly(voice_loop, seconds=0.6)

        assert received, "the verifier was never called"
        # Four frames had gone past when it fired; all four are the buffer.
        assert received[0].size == CHUNK_SAMPLES * 4

    async def test_a_failing_verifier_is_a_no_not_a_crash(self) -> None:
        """A speech model having a bad moment must cost one missed wake,
        never the microphone — "hey jarvis" never needed this path."""

        async def explodes(pcm: np.ndarray) -> bool:
            raise RuntimeError("the model fell over")

        voice_loop, spoken, _ = self._candidate_loop(explodes)
        await _run_briefly(voice_loop)
        assert spoken == []
        # Still running to be cancelled by _run_briefly, and still listening.
        assert voice_loop.state == VoiceState.DORMANT

    async def test_without_a_verifier_a_candidate_is_ignored(self) -> None:
        """The second stage is injected, so a caller that has no speech
        model (or does not want one on this path) gets exactly the old
        phrase-only behaviour rather than a crash."""
        mic = ScriptedMicrophone([_frame(QUIET)] * 20)
        spoken: list[str] = []

        async def _noop_command(pcm: np.ndarray) -> None: ...

        async def speak(text: str) -> None:
            spoken.append(text)

        voice_loop = VoiceLoop(
            mic,
            on_command=_noop_command,
            speak=speak,
            detector=FiresOnceDetector(signal=WakeSignal.CANDIDATE),  # type: ignore[arg-type]
        )
        await _run_briefly(voice_loop, seconds=0.5)
        assert spoken == []

    async def test_status_counts_candidates_and_confirmations(self) -> None:
        """The synthesized sweep set the gate; these counters are how the
        owner finds out whether it is right for their own voice and room."""

        async def confirms(pcm: np.ndarray) -> bool:
            return True

        voice_loop, _, _ = self._candidate_loop(confirms)
        await _run_briefly(voice_loop)
        wake = voice_loop.status()["wake_word"]
        assert wake["verification"] == "on"
        assert wake["candidates"] == 1
        assert wake["candidates_confirmed"] == 1
