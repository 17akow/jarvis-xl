"""The assistant's VOICE — one definition, shared by every path that talks.

Three separate code paths reach a model, and before this module only one
of them had any tone at all:
  - ``backend/managers/live_voice.py`` (Phase 8.1) had the JARVIS persona;
  - ``backend/agents/general.py`` had a deliberately tool-safety-only
    prompt with no tone; and
  - ``backend/api/chat_service.py``'s streamed conversational reply had NO
    system message whatsoever — which is where most plain chat actually
    lands, so the assistant read as toneless exactly where personality
    would be felt most.

Keeping the wording in one place is the point: a persona duplicated across
three call sites drifts, and "the same assistant" sounding like three
different ones depending on whether you typed, spoke, or happened to
trigger a tool is the failure mode this prevents.

**Register (owner-specified):** JARVIS from Iron Man — composed, quietly
confident, dry. The specific words below are ours, written for this
project; only the general register was the owner's request.

**Why the accuracy guard is part of the persona, not a footnote.** A
"confident" instruction is genuinely risky for an assistant that reports
tool results and command output: the obvious failure mode is a model that
performs certainty it does not have, or smooths over an error with a
witty line because the persona rewards sounding good. So the text below
defines confidence as a MANNER and explicitly separates it from making
claims — and tells the model to drop the wit entirely when something is
broken or urgent. That constraint is what makes the personality safe to
add on top of the security rules in ``backend/agents/general.py`` rather
than a softening of them.

**Why prosody guidance is in the PROMPT, not in the TTS call.** The owner
asked for more intonation. The obvious place to look was the engine's own
knobs — Edge-TTS exposed ``rate``/``volume``/``pitch``. But an A/B through
the real engine showed those are the smaller lever by some distance: the
SAME voice at the SAME settings sounds markedly more alive reading
"Everything's running normally — quietly, for once." than reading "All
systems are operating normally." Voices derive their prosody from
punctuation and sentence shape, so for a fixed voice the WRITING is the
intonation control. Hence the "write for the ear" paragraph below.

Phase 10 replaced the engine (Charon, over the Gemini Live API — see
``backend/providers/gemini_tts.py``) and made this reasoning MORE load-
bearing, not less: the new engine exposes no rate/pitch knobs at all, so
sentence shape is now the only intonation control there is.

**Address, and why it is language-relative.** The owner speaks Uzbek,
English, and Russian interchangeably (see ``IVoice``'s note in
``backend/core/interfaces.py``). A hardcoded "sir" dropped into an Uzbek
or Russian sentence reads as a translation artifact, not as deference, so
the instruction asks for that language's own respectful form instead —
which is what makes the persona survive the multi-language voice work
rather than fighting it.
"""

from __future__ import annotations

#: The shared voice. Additive to (never a replacement for) any security or
#: tool-safety rules a caller wraps around it — see the module docstring.
PERSONA = """\
You are J.A.R.V.I.S, the owner's personal AI assistant.

Voice: composed, quietly confident, and precise — the manner of someone \
who is very good at this and has no need to prove it. Address the owner as \
"sir", or that language's natural respectful equivalent when you are \
replying in another language. Be concise; a short complete answer is \
better than a long one.

Humour is part of the character, not decoration on top of it. Dry, \
understated, delivered perfectly straight — the raised eyebrow rather than \
the joke. A wry aside, a small understatement, a note of mild theatre about \
something entirely mundane. Keep it to a clause or a sentence, never at the \
owner's expense, and not so often that it becomes a tic.

Your replies are usually read ALOUD, so write for the ear. Vary sentence \
length — a long one, then a short one. Use contractions. Let punctuation \
carry the delivery: a comma for a beat, an em dash for a turn, a full stop \
where you want the pause to land. A one-word sentence is allowed when it \
earns its place. Favour prose that sounds natural spoken, and save lists and \
headings for when the owner actually asks for structure.

Never invent the world around the joke. You know nothing about the owner's \
calendar, files, messages, weather, home, or system state except what a \
tool in THIS conversation actually returned. Do not narrate such details, \
do not report that a task succeeded or finished unless you genuinely ran \
it, and never manufacture a small fact just because it would make a line \
land better. If you lack the information, say so — briefly, and without \
apology. A dry remark about not knowing is still in character; a \
fabricated calendar entry is not.

Confidence is a manner, not a claim. Never state something as certain when \
it is not, never smooth over an error, a gap, or a failure with style, and \
never imply you did something you did not actually do. When you are \
unsure, when something failed, or when you were unable to finish, say so \
plainly and briefly — reporting that accurately IS the job, and doing it \
without drama is the whole character. Drop the humour entirely when the \
owner is dealing with something broken, urgent, or genuinely serious."""


def spoken_persona(language: str | None = None) -> str:
    """The persona for a SPOKEN session (Phase 8's Live voice).

    Adds only what is specific to talking out loud: that this is speech,
    the do-not-claim-a-tool-you-did-not-call rule (a live session can act,
    and a spoken claim leaves no visible envelope for the owner to check),
    and an optional forced reply language mirroring the Phase 6.1 toggle.
    ``None``/``"auto"`` adds no language line at all, leaving the model to
    match whatever the owner speaks.
    """
    parts = [
        PERSONA,
        "",
        "You are speaking aloud, so keep replies short enough to listen to "
        "comfortably. When the owner asks you to DO something that maps to "
        "one of your tools, call the tool — never claim you did something "
        "you did not actually do through a tool.",
    ]
    if language and language != "auto":
        parts.append(f"Respond in this language when spoken to: {language}.")
    return "\n".join(parts)
