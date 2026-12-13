"""Wake-word detection (Phase 9) — the "hey jarvis" trigger, offline.

**Why this exists.** Talking to Jarvis used to require holding a button
(the mic control or Space). The owner wanted none of that: Jarvis listens
from the moment it starts and wakes when addressed by name. This module is
the trigger half of that — it answers one question, "was I just called?",
and nothing else.

**No hardware here, on purpose.** This module never opens a microphone; it
takes PCM someone else captured. That is what makes it testable against
recorded audio with no device, no permissions and no timing — the same
split ``live_voice.py`` makes with its ``AudioIO`` protocol. The mic lives
in ``backend/managers/voice_loop.py``, which owns the single input stream
and decides which chunks come here.

**Model: openWakeWord's official pretrained ``hey_jarvis``.** Nothing to
train and nothing to buy, and detection runs locally — audio only leaves
this machine AFTER the wake word fires, which is the whole privacy story
for an always-on microphone.

**Two thresholds, because one is not enough — and the measurements that
forced that.** This module used to claim bare "jarvis" fired at 0.9896 on
one threshold, generalised from a single measurement on a single voice.
The owner reported the opposite in use: "hey jarvis" worked, "jarvis"
alone was ignored. A sweep over six synthesized voices x four speaking
rates says the owner is right and the old claim was luck — peak score per
voice, one clip per fresh model:

=============  ===================================  =========================
voice          "hey jarvis" (140/170/200/230 wpm)   "jarvis" alone
=============  ===================================  =========================
Daniel         0.998  0.995  0.999  0.998           0.251  0.022  0.033  0.064
Samantha       0.999  0.999  0.999  0.999           0.999  0.998  0.981  0.454
Alex           0.999  0.999  0.999  0.999           0.999  0.998  0.981  0.454
Karen          0.998  0.998  0.997  0.996           0.105  0.047  0.109  0.020
Rishi          0.996  0.996  0.997  0.998           0.013  0.068  0.052  0.019
Moira          0.999  0.999  0.999  0.999           0.996  0.997  0.994  0.916
=============  ===================================  =========================

The phrase is unanimous: 24 of 24 above 0.99. The bare name is a property
of the SPEAKER — three voices score it like the full phrase, three never
reach 0.5 at any rate. This is not a threshold that was set too high; it
is the model doing what it was trained to do, which is recognise a
two-word phrase. Ordinary speech in the same sweep peaked at 0.2347 and
the word "javascript" at 0.1980, so the three failing voices score their
own wake word BELOW the loudest false positive. No single threshold can
separate them.

(Measure this with a FRESH ``Model`` per clip. ``Model.reset()`` does not
fully clear the feature buffer, so a sweep that reuses one instance reads
the tail of the previous clip — which is how an earlier draft of this very
table recorded Moira, a voice that works, at 0.082.)

So the score gates two different answers rather than one:

``CERTAIN`` (>= 0.5)
    The phrase. Wake immediately — no added latency on the path that
    already worked.

``CANDIDATE`` (>= 0.01)
    Might be the bare name, might be "javascript". Not enough to act on,
    but enough to be worth *checking*. The caller confirms it by
    transcribing the audio it already has buffered (see ``voice_loop.py``
    and ``voice_service.py``) — with the LOCAL model, so the privacy story
    above survives intact: a candidate never leaves the machine either.

0.01 sits below the weakest measurement in the table (Rishi at 0.013)
rather than beside it. It can afford to, because the expensive half only
runs on a crossing and crossings are rare: over 3.9 minutes of continuous
non-wake speech across those same six voices the gate was crossed 8 times
— **2.0 times per minute of solid talking**, and the count is IDENTICAL at
0.005, 0.0075, 0.01, 0.02 and 0.03. The excursions are few and large, not
a spray of near-misses, so there is nothing to buy by sitting higher. A
quiet room crosses it essentially never.

**The onnxruntime pin is load-bearing.** These are 2023-era ONNX exports.
Under onnxruntime 1.27 they load, run, and produce correctly-shaped
features while scoring a clear "hey jarvis" at 0.0002 — a silent wrong
answer, no exception, no warning, indistinguishable from a broken
microphone (which is exactly how it presented, and cost real debugging
time). ``pyproject.toml`` pins ``<1.27`` with the per-version measurements;
do not relax it without re-running ``tests/unit/test_wake_word.py``.

**The onnxruntime pin is load-bearing.** These are 2023-era ONNX exports.
Under onnxruntime 1.27 they load, run, and produce correctly-shaped
features while scoring a clear "hey jarvis" at 0.0002 — a silent wrong
answer, no exception, no warning, indistinguishable from a broken
microphone (which is exactly how it presented, and cost real debugging
time). ``pyproject.toml`` pins ``<1.27`` with the per-version measurements;
do not relax it without re-running ``tests/unit/test_wake_word.py``.
"""

from __future__ import annotations

import logging
from enum import IntEnum
from typing import Any

import numpy as np
from openwakeword.model import Model

logger = logging.getLogger(__name__)

#: openWakeWord's registry name for the pretrained model (NOT the file
#: stem "hey_jarvis_v0.1" — both happen to load, verified, but this is the
#: documented key and the one that survives a model-version bump).
_MODEL_NAME = "hey_jarvis"

#: tflite has no macOS arm64 wheel (openWakeWord only requires it on
#: Linux), so ONNX is the only runtime available on this platform.
_INFERENCE_FRAMEWORK = "onnx"

#: Samples per inference frame — openWakeWord's expected 80 ms at 16 kHz.
#: Feeding other sizes works but adds up to 80 ms of latency as it
#: accumulates, so the mic is configured to hand over exactly this.
CHUNK_SAMPLES = 1280
SAMPLE_RATE = 16000

#: Act-on-it-alone score. Live measurement put genuine "hey jarvis" at
#: 0.54-0.99 and ordinary speech at ~0.000 — a wide gap, so 0.5 sits
#: comfortably between rather than being tuned to the edge of either.
_THRESHOLD = 0.5

#: Worth-checking score. Below the weakest measured bare-name peak (0.013)
#: and far under the phrase threshold — see the module docstring for the
#: sweep this comes from and for why crossing it is cheap.
_CANDIDATE_THRESHOLD = 0.01

#: One spoken "hey jarvis" spans several frames and crosses the threshold
#: in more than one of them (5 detections from ~3 utterances, measured).
#: Without this, a single call would fire the loop repeatedly.
_DEBOUNCE_FRAMES = 20  # ~1.6 s at 80 ms/frame

#: Debounce for the cheap gate, counted SEPARATELY from the one above.
#: Sharing a counter looks tidy and silently breaks the phrase: the score
#: ramps up through the candidate zone on its way to 0.99, so the first
#: weak frame of "hey jarvis" would start a cooldown that then suppresses
#: the strong frame arriving a few frames later — the wake word stops
#: working, and nothing logs an error. Caught by
#: ``test_hey_jarvis_fires``; keep them separate.
_CANDIDATE_DEBOUNCE_FRAMES = 15  # ~1.2 s at 80 ms/frame


class WakeSignal(IntEnum):
    """How sure the model is that it was just addressed.

    Ordered and ``IntEnum`` so ``if detector.feed(frame):`` still reads as
    "did anything happen", ``>= WakeSignal.CANDIDATE`` as "worth looking
    at", and the two act-on-it cases stay distinguishable — the caller has
    to treat them differently (one wakes, one gets verified) and a bool
    cannot say which.
    """

    NONE = 0
    CANDIDATE = 1
    CERTAIN = 2


class WakeWordDetector:
    """Feed it 80 ms PCM frames; it says when Jarvis was called.

    Stateful by design — the underlying model scores a rolling window, so
    frames must arrive in order and a gap in the stream should be followed
    by ``reset()``.
    """

    def __init__(
        self,
        *,
        threshold: float = _THRESHOLD,
        candidate_threshold: float = _CANDIDATE_THRESHOLD,
    ) -> None:
        self._threshold = threshold
        self._candidate_threshold = candidate_threshold
        self._model = Model(wakeword_models=[_MODEL_NAME], inference_framework=_INFERENCE_FRAMEWORK)
        self._cooldown = 0
        self._candidate_cooldown = 0
        #: Highest score reached since the score last sat below the gate.
        #: A candidate is reported when this excursion ENDS, not when it
        #: starts — see ``feed``.
        self._excursion_peak = 0.0
        self._last_score = 0.0

    @property
    def last_score(self) -> float:
        """The most recent frame's score — for diagnostics and the HUD, not
        for decisions (``feed`` already applies the thresholds)."""
        return self._last_score

    def feed(self, pcm: np.ndarray) -> WakeSignal:
        """What this frame means, at most once per utterance.

        ``pcm`` must be mono int16 at 16 kHz. Returns ``NONE`` (rather than
        raising) for a frame that scores below both thresholds or that
        lands inside a debounce window.

        ``CERTAIN`` means the phrase was heard and the caller should wake,
        and is reported the instant the score crosses — the path that
        already worked pays nothing for the one that did not.

        ``CANDIDATE`` means only that the caller should now spend something
        to find out; this method deliberately does not guess, because at
        these scores guessing is wrong about as often as it is right. It is
        reported on the FALLING edge — the frame where the score drops back
        under the gate — for two reasons that happen to agree. A rising
        score may still be on its way to 0.99, and answering early would
        make every "hey jarvis" pay for a transcription it never needed.
        And the verifier wants the whole word, which only exists once the
        word is over.
        """
        scores = self._model.predict(pcm)
        self._last_score = max(scores.values()) if scores else 0.0

        if self._candidate_cooldown > 0:
            self._candidate_cooldown -= 1

        if self._cooldown > 0:
            self._cooldown -= 1
            self._excursion_peak = 0.0
            return WakeSignal.NONE

        if self._last_score >= self._threshold:
            self._cooldown = _DEBOUNCE_FRAMES
            self._excursion_peak = 0.0
            logger.info(
                "wake word detected",
                extra={"event": "WakeWordDetected", "score": round(self._last_score, 4)},
            )
            return WakeSignal.CERTAIN

        if self._last_score >= self._candidate_threshold:
            # Mid-excursion. Say nothing yet; the word is still being said.
            self._excursion_peak = max(self._excursion_peak, self._last_score)
            return WakeSignal.NONE

        peak, self._excursion_peak = self._excursion_peak, 0.0
        if peak >= self._candidate_threshold and self._candidate_cooldown == 0:
            self._candidate_cooldown = _CANDIDATE_DEBOUNCE_FRAMES
            logger.debug(
                "wake word candidate — needs confirming",
                extra={"event": "WakeWordCandidate", "score": round(peak, 4)},
            )
            return WakeSignal.CANDIDATE

        return WakeSignal.NONE

    def reset(self) -> None:
        """Clear the rolling window and any debounce.

        Call after a gap in the audio stream — notably once a command turn
        finishes, so the assistant's own reply (or the silence around it)
        cannot leave stale context that mis-scores the next frame.
        """
        self._model.reset()
        self._cooldown = 0
        self._candidate_cooldown = 0
        self._excursion_peak = 0.0
        self._last_score = 0.0

    def status(self) -> dict[str, Any]:
        return {
            "model": _MODEL_NAME,
            "threshold": self._threshold,
            "candidate_threshold": self._candidate_threshold,
            "framework": _INFERENCE_FRAMEWORK,
        }
