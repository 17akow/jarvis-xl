// The one piece of Phase 6 frontend logic that is genuinely
// security-relevant: mapping a voice reply to an approval decision must be
// fail-secure (Task 4) -- anything short of a clear, short affirmative is
// a denial, exactly like the backend's existing approval-timeout rule.

import { describe, expect, it } from "vitest";
import { mapVoiceApprovalAnswer, replyVoiceLanguage } from "./voice";

describe("mapVoiceApprovalAnswer", () => {
  it.each(["yes", "Yes", "YES.", "yeah", "yep", "yup", "approve", "confirm", "confirmed"])(
    "%s -> approved",
    (transcript) => {
      expect(mapVoiceApprovalAnswer(transcript)).toBe(true);
    },
  );

  it.each([
    "no",
    "nope",
    "don't",
    "no way",
    "cancel",
    "stop",
    "",
    "   ",
    "ok",
    "sure",
    "maybe",
    "hmm",
  ])("%s -> denied", (transcript) => {
    expect(mapVoiceApprovalAnswer(transcript)).toBe(false);
  });

  it("an unclear/garbled transcript is denied, not approved", () => {
    expect(mapVoiceApprovalAnswer("mumble mumble something unclear")).toBe(false);
  });

  it("a long sentence merely containing an affirmative word is NOT approved", () => {
    // Fail-secure: only a short, unambiguous utterance approves -- "yes"
    // buried in a longer, different sentence must not.
    expect(mapVoiceApprovalAnswer("yes I was saying something else entirely")).toBe(false);
  });

  it("a leading affirmative with a short qualifier still approves", () => {
    expect(mapVoiceApprovalAnswer("yes please")).toBe(true);
  });

  it("punctuation-only or whitespace-only input is denied", () => {
    expect(mapVoiceApprovalAnswer("...")).toBe(false);
    expect(mapVoiceApprovalAnswer("!?")).toBe(false);
  });
});

// Phase 6.1: per-language word lists, using exactly what faster-whisper was
// live-verified to produce (see voice_manager.py's module docstring), not
// assumed/dictionary spelling.
describe("mapVoiceApprovalAnswer with a language tag", () => {
  it.each(["да", "Да", "ДА."])("ru: %s -> approved", (transcript) => {
    expect(mapVoiceApprovalAnswer(transcript, "ru")).toBe(true);
  });

  it.each(["нет", "не", "отмена", ""])("ru: %s -> denied", (transcript) => {
    expect(mapVoiceApprovalAnswer(transcript, "ru")).toBe(false);
  });

  it.each(["ha", "Ha", "HA!"])("uz: %s -> approved", (transcript) => {
    expect(mapVoiceApprovalAnswer(transcript, "uz")).toBe(true);
  });

  it.each(["yoq", "yo'q", ""])("uz: %s -> denied", (transcript) => {
    expect(mapVoiceApprovalAnswer(transcript, "uz")).toBe(false);
  });

  it("a Russian word is never approved under the English list, and vice versa", () => {
    // Cross-language collision would be a false-approval risk; each list
    // is checked in isolation, not merged.
    expect(mapVoiceApprovalAnswer("да", "en")).toBe(false);
    expect(mapVoiceApprovalAnswer("yes", "ru")).toBe(false);
    expect(mapVoiceApprovalAnswer("ha", "en")).toBe(false);
  });

  it("an unrecognized or missing language falls back to the English list", () => {
    expect(mapVoiceApprovalAnswer("yes", null)).toBe(true);
    expect(mapVoiceApprovalAnswer("yes", "fr")).toBe(true);
    expect(mapVoiceApprovalAnswer("да", "fr")).toBe(false);
  });

  it("Cyrillic text is not stripped by normalization (regression guard)", () => {
    // An a-z-only regex would silently reduce any Cyrillic transcript to
    // "", always denying even a clear "да" -- caught during Phase 6.1's
    // verification, guarded here so it can't silently regress.
    expect(mapVoiceApprovalAnswer("Подтверждаю", "ru")).toBe(false); // not in the approved list
    expect(mapVoiceApprovalAnswer("да, конечно", "ru")).toBe(true); // but "да" IS recognized
  });
});

// Phase 6.2: which voice the assistant REPLIES in. The bug this closes:
// only push-to-talk ever set a language, so typing Uzbek (or the
// session-start notification) spoke Uzbek text in the ENGLISH voice.
describe("replyVoiceLanguage", () => {
  it("an explicit toggle wins over the last detected language", () => {
    // The owner selecting "uz" is a current, deliberate statement of
    // intent; a detected language is a reading from a previous turn.
    expect(replyVoiceLanguage("uz", "en")).toBe("uz");
    expect(replyVoiceLanguage("ru", "en")).toBe("ru");
    expect(replyVoiceLanguage("en", "ru")).toBe("en");
  });

  it("an explicit toggle applies even when nothing has been transcribed yet", () => {
    // The typed-message path: lastDetected stays null for a whole session
    // if the owner never uses push-to-talk. This is the case that used to
    // fall through to the English voice.
    expect(replyVoiceLanguage("uz", null)).toBe("uz");
  });

  it("auto falls back to the last detected language", () => {
    // Preserves "respond in the same language you spoke" for English and
    // Russian, whose auto-detection is accurate.
    expect(replyVoiceLanguage("auto", "ru")).toBe("ru");
    expect(replyVoiceLanguage("auto", "en")).toBe("en");
  });

  it("auto with nothing detected yet sends no language at all", () => {
    // null (not "en") -- the backend's own _voice_for_language owns the
    // English fallback; the frontend does not duplicate that decision.
    expect(replyVoiceLanguage("auto", null)).toBeNull();
  });
});
