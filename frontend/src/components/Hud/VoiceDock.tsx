// The dock: one status line, one text field, one language selector.
//
// It used to also carry a Live-session button and a "Speak" checkbox.
// Both are gone at the owner's request, and both were carrying a bug that
// went with them:
//
//   Live      The button reported the wrong thing. Since Phase 9 the
//             ALWAYS-ON voice loop reports its state through the same
//             `live_state` message a Gemini Live session used, so merely
//             being listened to lit the button red and relabelled it "End
//             Live" -- offering to end a session that was never started.
//             With no button there is no lie, and no second way to talk
//             to Jarvis competing with just talking to it.
//
//   Speak     A checkbox that defaulted to OFF and gated only TYPED
//             replies -- a spoken turn was answered out loud regardless,
//             by the backend's own loop. So the default was an assistant
//             that answered aloud when spoken to and silently when typed
//             to, for no reason a user could infer. Every reply is spoken
//             now (see useJarvisSession's speak()).
//
// Status line values are each backed by real state. The brief's own
// example wording was "RUNNING <tool>", but no WS message names which
// tool is executing until it's already finished (tool_result arrives only
// on completion -- see api/types.ts) -- fabricating a tool name mid-flight
// would violate THE ONE INVARIANT. "AWAITING APPROVAL" is the honest
// substitute: it's real (pendingApproval.kind === "tool_execution"), and
// still tells the owner something real is in flight.

import type { FormEvent } from "react";
import { useState } from "react";
import type { JarvisSession, LanguagePreference } from "../../hooks/useJarvisSession";

interface VoiceDockProps {
  session: JarvisSession;
}

function statusLabel(session: JarvisSession): string {
  if (session.speaking) return "SPEAKING";
  if (session.listening) return "LISTENING";
  if (session.pendingApproval?.kind === "tool_execution") return "AWAITING APPROVAL";
  if (session.sending) return "PROCESSING";
  return "IDLE";
}

export function VoiceDock({ session }: VoiceDockProps) {
  const [input, setInput] = useState("");
  const busy = session.sending || !!session.pendingApproval;

  function handleSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const text = input.trim();
    if (!text) return;
    setInput("");
    session.sendUserText(text);
  }

  return (
    <div className="flex items-center gap-3 rounded-md border border-hud-accent/15 bg-hud-panel/55 p-3 backdrop-blur-sm">
      <span className="shrink-0 font-hud-mono text-xs tracking-widest text-hud-accent">
        {statusLabel(session)}
      </span>

      <form onSubmit={handleSubmit} className="flex flex-1 gap-2">
        <input
          className="min-w-0 flex-1 rounded border border-hud-accent/15 bg-hud-bg-2 px-2 py-1.5 text-xs text-hud-text placeholder:text-hud-text-faint"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          placeholder="Type a message, or just say “hey jarvis”…"
          disabled={busy}
        />
        <button
          type="submit"
          className="rounded bg-hud-accent px-3 py-1.5 text-xs font-semibold text-hud-bg disabled:opacity-40"
          disabled={busy || !input.trim() || !session.connected}
        >
          Send
        </button>
      </form>

      <select
        className="shrink-0 rounded border border-hud-accent/15 bg-hud-bg-2 px-1 py-1 text-[11px] text-hud-text"
        value={session.languagePref}
        onChange={(event) => session.setLanguagePref(event.target.value as LanguagePreference)}
        title="Auto works well for English/Russian. Uzbek needs to be selected explicitly."
      >
        <option value="auto">Auto</option>
        <option value="en">English</option>
        <option value="ru">Русский</option>
        <option value="uz">O'zbek</option>
      </select>
    </div>
  );
}
