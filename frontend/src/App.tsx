// View toggle (Phase 7): the HUD is the cinematic primary view; the plain
// ChatWindow stays reachable as a fallback -- e.g. for debugging governed
// flows without the visualization's overhead, or if the HUD's animation
// underperforms on some machine. Preference persists across restarts so
// switching to plain view once doesn't need repeating every launch.
// ARCHITECTURE.md §5: this is presentation-only routing between two views
// of the exact same session state -- no logic lives in this component.

import { useState } from "react";
import { ChatWindow } from "./components/ChatWindow";
import { Hud } from "./components/Hud/Hud";
import { CoworkZone } from "./pages/CoworkZone/CoworkZone";

const VIEW_STORAGE_KEY = "jarvis.view";
type ViewMode = "hud" | "plain" | "cowork";

function readStoredView(): ViewMode {
  try {
    const stored = localStorage.getItem(VIEW_STORAGE_KEY);
    if (stored === "plain" || stored === "cowork") return stored;
    return "hud";
  } catch {
    return "hud";
  }
}

function persistView(view: ViewMode): void {
  try {
    localStorage.setItem(VIEW_STORAGE_KEY, view);
  } catch {
    // No durable storage available -- the toggle still works for this
    // session, it just won't be remembered next launch.
  }
}

export function App() {
  const [view, setView] = useState<ViewMode>(readStoredView);

  function switchTo(next: ViewMode): void {
    setView(next);
    persistView(next);
  }

  // A third view rather than a router: adding react-router for one
  // read-only panel is a dependency this project does not need
  // (PROJECT_RULES §21 -- "can existing code solve the problem?"). The
  // existing toggle already persists a choice across restarts, and the
  // Cowork Zone is a full-screen surface like the other two, not a route
  // nested inside one.
  if (view === "cowork") {
    return <CoworkZone onExit={() => switchTo("hud")} />;
  }

  if (view === "plain") {
    return (
      <div className="relative">
        <button
          type="button"
          onClick={() => switchTo("hud")}
          className="absolute top-2 right-2 z-10 rounded border border-gray-300 bg-white px-2 py-1 text-xs text-gray-600"
        >
          HUD view
        </button>
        <button
          type="button"
          onClick={() => switchTo("cowork")}
          className="absolute top-2 right-24 z-10 rounded border border-gray-300 bg-white px-2 py-1 text-xs text-gray-600"
        >
          Cowork
        </button>
        <ChatWindow />
      </div>
    );
  }

  return <Hud onSwitchToPlain={() => switchTo("plain")} onSwitchToCowork={() => switchTo("cowork")} />;
}
