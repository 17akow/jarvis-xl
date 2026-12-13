"""Which Gemini models this project talks to — in ONE place.

**Why this module exists.** The same model string used to be hardcoded in
five separate adapters. When Google retired it, every one of them started
failing at once and fixing it meant finding all five. That is the whole
argument: a model name is not a per-adapter detail, it is a deployment
fact, and it changes on Google's schedule rather than ours.

**How it broke, so the next person recognises it instantly.** A brand-new
Google Cloud project could not call ``gemini-2.5-flash`` at all::

    404 NOT_FOUND. This model models/gemini-2.5-flash is no longer
    available to new users. Please update your code to use a newer model.

The trap is that ``client.models.list()` STILL RETURNS IT. The list is the
catalogue, not an entitlement — a retired model stays visible and 404s when
called. So "is it in the list" proves nothing; the only reliable check is a
one-token ``generate_content`` against the key you actually use::

    .venv/bin/python -c "
    import asyncio
    from google import genai
    from backend.security.secrets import get_api_key
    c = genai.Client(api_key=get_api_key('gemini'))
    print(asyncio.run(c.aio.models.generate_content(
        model='gemini-3.6-flash', contents='Say OK')).text)"

**Pinned, not ``-latest``.** ``gemini-flash-latest`` is an alias that would
never 404 and was genuinely tempting for exactly that reason. It is not
used, for the same reason ``pyproject.toml`` pins onnxruntime: a model that
changes underneath the project changes how it behaves — prompt tuning, the
wake-word verification prompt, the length of a spoken reply — with no
commit, no diff, and nothing to bisect. A pinned model fails LOUDLY on a
known date with a 404 that names itself. This file is where you change it,
and the probe above is how you pick the replacement.
"""

from __future__ import annotations

#: The general-purpose model: chat, agent tool-calling, transcription,
#: web-grounded search and image understanding all use it.
#:
#: **This reverses a documented decision, so here is why.** ``gemini.py``
#: carried a long comment pinning 2.5-flash and explicitly REJECTING
#: 3.6-flash, on a live measurement: 3.6-flash succeeded 1 of 3 streaming
#: calls, the two others timing out entirely, and its one success took
#: ~4.2s to first token against 2.5-flash's ~1.0-1.5s.
#:
#: That measurement does not reproduce. Re-run on the fresh project,
#: time-to-first-token over two streaming calls each::
#:
#:     gemini-3.6-flash        1.43s  1.28s   both ok
#:     gemini-3.5-flash        1.56s  1.34s   both ok
#:     gemini-3.1-flash-lite   0.43s  0.44s   both ok
#:
#: 3.6-flash now matches the figures 2.5-flash was chosen for. The original
#: comment noted, in the same breath, a quota-exceeded error against
#: 3.6-flash — which is very likely what the two "timeouts" actually were.
#: A model measured through an exhausted quota is being measured for the
#: wrong thing, and that is the lesson worth keeping from it.
#:
#: flash-lite is three times faster and NOT chosen: the agent loop depends
#: on function calling and multi-step reasoning, which is exactly what the
#: lite tier trims. Speed is not the binding constraint here.
#:
#: Verified on a fresh project 2026-08-08: generateContent, function
#: calling, and image input.
FLASH = "gemini-3.6-flash"

#: The speaking voice (Charon). DELIBERATELY UNCHANGED, and not merely
#: out of caution: ``gemini_tts.py`` warns that a different native-audio
#: model is a different-sounding Charon, and the owner picked this voice by
#: ear. It survived the project move untouched — verified on the new key,
#: 28800 bytes of 24kHz PCM, voice still Charon.
#:
#: A different model from FLASH because it is a different PROTOCOL —
#: ``bidiGenerateContent``, a streaming Live session — not merely a
#: different size. See ``gemini_tts.py`` for why the assistant speaks
#: through a Live model at all.
NATIVE_AUDIO = "models/gemini-2.5-flash-native-audio-preview-12-2025"
