// Deliberately plain — no HUD, no animation, no styling effort beyond
// "usable." Proving the governance flow works (approval prompts, tool
// results) is the point of this component; the HUD (Phase 7) is the
// cinematic primary view, reachable via the toggle in App.tsx. Both
// consume the SAME useJarvisSession() hook -- this component owns no
// chat/voice/approval logic of its own, only its own layout.

import { useState, type FormEvent } from "react";
import { useJarvisSession, type LanguagePreference } from "../hooks/useJarvisSession";

export function ChatWindow() {
  const session = useJarvisSession();
  const [input, setInput] = useState("");


  function handleSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const text = input.trim();
    if (!text) return;
    setInput("");
    session.sendUserText(text);
  }

  const { pendingApproval, sending, connected } = session;

  return (
    <div className="mx-auto flex h-screen max-w-2xl flex-col p-4 font-sans">
      <div className="mb-4 flex items-baseline justify-between">
        <h1 className="text-lg font-semibold text-gray-800">J.A.R.V.I.S</h1>
        <div className="flex items-center gap-3">
          {/* No "Speak responses" toggle: replies are always spoken now.
              See useJarvisSession's speak() for why the checkbox went. */}
          <label className="flex items-center gap-1 text-xs text-gray-500">
            Language
            <select
              className="rounded border border-gray-300 text-xs"
              value={session.languagePref}
              onChange={(event) =>
                session.setLanguagePref(event.target.value as LanguagePreference)
              }
              title="Auto works well for English/Russian. Uzbek needs to be selected explicitly — see the app notes on why."
            >
              <option value="auto">Auto</option>
              <option value="en">English</option>
              <option value="ru">Русский</option>
              <option value="uz">O'zbek</option>
            </select>
          </label>
          <span className="text-xs text-gray-400">
            {connected ? "connected" : "connecting…"}
            {session.correlationId && ` · session ${session.correlationId}`}
          </span>
        </div>
      </div>

      <div className="flex-1 space-y-2 overflow-y-auto rounded border border-gray-300 p-3">
        {session.messages.length === 0 && (
          <p className="text-sm text-gray-400">
            Type a message, or a tool command like{" "}
            <code>{'/tool {"tool":"filesystem_read","operation":"list","arguments":{"path":"docs"}}'}</code>
          </p>
        )}
        {session.messages.map((message) => {
          if (message.role === "notice") {
            return (
              <p key={message.id} className="whitespace-pre-wrap text-xs italic text-amber-700">
                {message.text}
              </p>
            );
          }
          return (
            <div
              key={message.id}
              className={`max-w-[80%] rounded px-3 py-2 text-sm ${
                message.role === "user"
                  ? "ml-auto bg-blue-100 text-blue-900"
                  : "mr-auto bg-gray-100 text-gray-900"
              }`}
            >
              <p className="whitespace-pre-wrap">{message.text}</p>
              {message.provider && (
                <p className="mt-1 text-[10px] text-gray-400">via {message.provider}</p>
              )}
            </div>
          );
        })}
      </div>

      {pendingApproval && (
        <div className="mt-3 rounded border border-amber-400 bg-amber-50 p-3 text-sm">
          <p className="font-medium">{pendingApproval.title}</p>
          <p className="mb-1 text-gray-700">{pendingApproval.reason}</p>
          {pendingApproval.detail && (
            <p className="mb-2 break-all font-mono text-xs text-gray-500">
              {pendingApproval.detail}
            </p>
          )}
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => session.respondToApproval(true)}
              className="rounded bg-amber-600 px-3 py-1 text-xs font-medium text-white"
            >
              Approve
            </button>
            <button
              type="button"
              onClick={() => session.respondToApproval(false)}
              className="rounded border border-amber-600 px-3 py-1 text-xs font-medium text-amber-700"
            >
              Deny
            </button>
          </div>
        </div>
      )}

      {session.error && <p className="mt-2 text-sm text-red-600">{session.error}</p>}

      <form onSubmit={handleSubmit} className="mt-3 flex gap-2">
        <input
          className="flex-1 rounded border border-gray-300 px-3 py-2 text-sm"
          value={input}
          onChange={(event) => setInput(event.target.value)}
          placeholder={connected ? "Type a message, or just say “hey jarvis”…" : "Connecting…"}
          disabled={sending || !!pendingApproval}
        />
        <button
          type="submit"
          className="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          disabled={sending || !input.trim() || !connected || !!pendingApproval}
        >
          {sending ? "Sending…" : "Send"}
        </button>
      </form>
    </div>
  );
}
