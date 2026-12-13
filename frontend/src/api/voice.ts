// Thin REST client for the Phase 6 voice transport
// (backend/api/routes.py::build_voice_router). Voice is a TRANSPORT, not a
// new pipeline: transcribeAudio() only turns audio into text -- the caller
// (ChatWindow) feeds that text into the EXACT SAME ChatSocket.sendChat() /
// sendApprovalResponse() a typed message already uses. Nothing here knows
// about chat, sessions, or approval.
//
// STT only -- there is deliberately no TTS client here. One used to wrap
// POST /api/v1/voice/synthesize and hand the bytes to an <audio> element;
// Phase 7.1 moved playback into the backend process, so both that client
// and the endpoint behind it were removed rather than left as a second,
// unused way to reach synthesis. Speaking now goes out over the WS as a
// `speak_request` (see api/ws.ts) and plays through system audio.
//
// Multi-language (Phase 6.1): English and Russian auto-detect accurately
// (omit `language`); Uzbek auto-detection is a genuine, verified Whisper
// limitation (see backend/managers/voice_manager.py's module docstring)
// -- the caller must pass `language: "uz"` explicitly, sourced from the
// owner's own per-session preference (ChatWindow's language toggle), to
// force correct decoding. "Respond in the same language you spoke" is
// implemented by useJarvisSession remembering the `language` a
// transcription returned and threading it into the NEXT spoken reply --
// this module holds no state of its own. Which of the two language
// signals that reply actually uses is `replyVoiceLanguage` below (Phase
// 6.2), the one piece of that decision kept here as a pure function.

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";

export interface TranscribeResult {
  transcript: string;
  // ISO 639-1 (e.g. "en"/"ru"/"uz") -- the FORCED language if one was
  // passed in, else Whisper's own auto-detected guess (unreliable for
  // Uzbek). `null` alongside an empty (silent) transcript.
  language: string | null;
  // false on any network/HTTP failure or a TranscriptionError (corrupt/
  // undecodable audio) -- distinct from a genuinely empty (silent)
  // transcript, which is `ok: true, transcript: ""`. Callers that need
  // fail-secure behavior (voice approval) must treat BOTH as "no".
  ok: boolean;
}

export async function transcribeAudio(
  blob: Blob,
  language?: string | null,
): Promise<TranscribeResult> {
  try {
    const form = new FormData();
    form.append("audio", blob, "voice");
    if (language) form.append("language", language);
    const response = await fetch(`${BACKEND_URL}/api/v1/voice/transcribe`, {
      method: "POST",
      body: form,
    });
    if (!response.ok) return { transcript: "", language: null, ok: false };
    const envelope = (await response.json()) as ApiResponse<{
      transcript: string;
      language: string | null;
    }>;
    return { transcript: envelope.data.transcript, language: envelope.data.language, ok: true };
  } catch {
    return { transcript: "", language: null, ok: false };
  }
}

// Fail-secure voice-approval mapping (Task 4, extended for Phase 6.1):
// anything that is not a clear, whole-utterance affirmative is a denial --
// an unclear "yes" is exactly as safe as backend/api/approval.py's
// existing timeout rule ("no clear yes" means no). Deliberately small
// fixed word lists, not a second LLM call -- this is a transport concern,
// not a reasoning one.
//
// Per-language, not merged into one list: transcripts are already tagged
// with the language they were decoded in (forced for Uzbek, auto-detected
// for English/Russian), so checking only the matching list is more
// precise than a combined list would be, and avoids one language's short
// word coincidentally colliding with another's.
//
// Every word below is what faster-whisper ACTUALLY produced in live
// testing (Phase 6.1's investigation), not the dictionary/literary
// spelling -- e.g. Uzbek "Ha." (yes) reliably transcribes as "ha"/"ha!",
// not necessarily standard orthography, and only short, common words were
// found usable at all for Uzbek (see voice_manager.py's module docstring);
// the list is deliberately narrow rather than guessing untested variants.
const AFFIRMATIVE_WORDS: Record<string, Set<string>> = {
  en: new Set(["yes", "yeah", "yep", "yup", "approve", "approved", "confirm", "confirmed"]),
  ru: new Set(["да"]),
  uz: new Set(["ha"]),
};

function normalizeWords(transcript: string): string[] {
  // \p{L} (Unicode letter) -- NOT a-z -- so Cyrillic (Russian) and
  // diacritic Latin (Uzbek) survive normalization; an a-z-only regex here
  // would silently strip every Russian word to "", always failing to
  // match (caught during Phase 6.1's verification, not assumed correct).
  return transcript
    .toLowerCase()
    .replace(/[^\p{L}\s]/gu, "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
}

// Which language the assistant's SPOKEN reply should use (Phase 6.2).
//
// Two signals can say what language a reply belongs in, and they are not
// equally trustworthy:
//   - the owner's explicit toggle -- a deliberate, current statement of
//     intent, and the ONLY reliable signal for Uzbek, whose STT
//     auto-detection is a verified faster-whisper limitation (it reports
//     Albanian/Bengali/Persian for real Uzbek speech -- see
//     voice_manager.py's module docstring); and
//   - the language of the last transcription, which only exists after a
//     push-to-talk turn and can be a stale reading from several turns ago.
// So an explicit choice WINS, and the last-detected language is the
// fallback used only under "auto" (preserving "respond in the same
// language you spoke" for English/Russian, where auto-detect is accurate).
//
// This matters beyond tidiness: before this, every path to speech that
// ISN'T push-to-talk -- typing Uzbek, or the session-start workflow
// notification -- sent no language at all and got the ENGLISH voice
// reading Uzbek text. Live-measured on one Uzbek sentence: `null` and "en"
// produce the same audio down to the byte count (5.81s -- the English
// voice sounding out Uzbek orthography), versus 4.90s of natural speech
// from uz-UZ-SardorNeural. Guarded by the backend's
// test_omitting_the_language_speaks_uzbek_in_the_english_voice.
export function replyVoiceLanguage(preference: string, lastDetected: string | null): string | null {
  return preference === "auto" ? lastDetected : preference;
}

export function mapVoiceApprovalAnswer(transcript: string, language?: string | null): boolean {
  const words = normalizeWords(transcript);
  if (words.length === 0) return false;
  // "yes" and "yes please" approve; "yes delete everything else too" does
  // not -- a short, unambiguous utterance only, not a keyword found buried
  // in a longer sentence that could contain other content.
  if (words.length > 3) return false;
  const wordSet = AFFIRMATIVE_WORDS[language ?? "en"] ?? AFFIRMATIVE_WORDS.en;
  return wordSet.has(words[0]);
}
