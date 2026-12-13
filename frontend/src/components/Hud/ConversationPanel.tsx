// Conversation region (Phase 7 Task 2): the SAME session.messages the
// plain ChatWindow renders, from the SAME useJarvisSession() hook -- this
// component owns no chat logic, only its own dark/terminal-styled layout.

import type { ChatMessage } from "../../hooks/useJarvisSession";
import { HudEmptyState, HudPanel } from "./HudPanel";

export function ConversationPanel({ messages }: { messages: ChatMessage[] }) {
  return (
    <HudPanel title="Conversation" className="flex h-full flex-col">
      <div className="flex-1 space-y-2 overflow-y-auto">
        {messages.length === 0 && <HudEmptyState>No conversation yet.</HudEmptyState>}
        {messages.map((message) => {
          if (message.role === "notice") {
            return (
              <p key={message.id} className="text-xs italic text-hud-warn">
                {message.text}
              </p>
            );
          }
          return (
            <div key={message.id} className="text-xs">
              <span
                className={message.role === "user" ? "text-hud-accent" : "text-hud-text-dim"}
              >
                {message.role === "user" ? "you" : "jarvis"} ›
              </span>{" "}
              <span className="text-hud-text">{message.text}</span>
              {message.provider && (
                <span className="ml-1 text-[10px] text-hud-text-faint">via {message.provider}</span>
              )}
            </div>
          );
        })}
      </div>
    </HudPanel>
  );
}
