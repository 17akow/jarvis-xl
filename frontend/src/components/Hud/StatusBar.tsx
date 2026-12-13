// Status bar (Phase 7 Task 1): wordmark, live clock, real connection
// state, overall health dot, and the plain-view toggle. The clock is the
// one HUD element with no backend source by nature -- it's the browser's
// own clock, not a fabricated backend value.

import { useEffect, useState } from "react";
import type { HealthData } from "../../api/health";

function healthDotColor(health: HealthData | null): string {
  if (!health) return "bg-hud-bad";
  if (health.status === "healthy") return "bg-hud-good";
  if (health.status === "degraded") return "bg-hud-warn";
  return "bg-hud-bad";
}

interface StatusBarProps {
  connected: boolean;
  health: HealthData | null;
  onSwitchToPlain: () => void;
  onSwitchToCowork: () => void;
}

export function StatusBar({
  connected,
  health,
  onSwitchToPlain,
  onSwitchToCowork,
}: StatusBarProps) {
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);

  return (
    <div className="flex items-center justify-between border-b border-hud-border px-4 py-2">
      <div className="flex items-center gap-3">
        <span className="font-hud-mono text-sm font-semibold tracking-[0.2em] text-hud-accent">
          J.A.R.V.I.S
        </span>
        <span className="flex items-center gap-1.5 text-[11px] text-hud-text-dim">
          <span className={`h-1.5 w-1.5 rounded-full ${healthDotColor(health)}`} />
          {health?.status ?? "unreachable"}
        </span>
        <span className="text-[11px] text-hud-text-faint">
          {connected ? "connected" : "connecting…"}
        </span>
      </div>
      <div className="flex items-center gap-3">
        <span className="font-hud-mono text-xs text-hud-text-dim">
          {now.toLocaleTimeString()}
        </span>
        <button
          type="button"
          onClick={onSwitchToCowork}
          className="rounded border border-hud-border px-2 py-1 text-[11px] text-hud-text-dim hover:text-hud-text"
        >
          Cowork Zone
        </button>
        <button
          type="button"
          onClick={onSwitchToPlain}
          className="rounded border border-hud-border px-2 py-1 text-[11px] text-hud-text-dim hover:text-hud-text"
        >
          Plain view
        </button>
      </div>
    </div>
  );
}
