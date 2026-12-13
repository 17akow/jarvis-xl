// The Cowork Zone panel (COWORK_ZONE.md §15) -- Phase 0: read-only.
//
// Present: agent lanes, the live board, the event timeline. Absent, and
// deliberately so: the approval inbox, autonomy console, kill switch and
// content calendar §15 also specifies. Each needs backend machinery that
// this phase does not build, and the panel shows only what the backend
// can actually answer for.
//
// Presentation only (ARCHITECTURE.md §5): every decision this renders was
// made by the backend and read over the API.

import { useEffect, useState } from "react";

import { HudEmptyState, HudPanel } from "../../components/Hud/HudPanel";
import { AgentLanes } from "./AgentLanes";
import { EventTimeline } from "./EventTimeline";
import { ZoneBoard } from "./ZoneBoard";
import { useCoworkZone } from "./useCoworkZone";

interface CoworkZoneProps {
  onExit?: () => void;
}

/** Drives the lease countdowns. A ticking clock in the page rather than
 * inside each lane, so all lanes count down in step and one interval
 * serves the whole panel. */
function useClock(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [intervalMs]);
  return now;
}

export function CoworkZone({ onExit }: CoworkZoneProps) {
  const { zones, selectedZoneId, selectZone, status, tasks, events, connected, loading } =
    useCoworkZone();
  const now = useClock();

  const zone = status?.zone ?? zones?.find((z) => z.id === selectedZoneId) ?? null;

  return (
    <div className="min-h-screen bg-hud-bg p-4 text-hud-text">
      <header className="mb-4 flex items-center justify-between">
        <div className="flex items-baseline gap-3">
          <h1 className="font-hud-mono text-sm tracking-[0.14em] text-hud-accent uppercase">
            Cowork Zone
          </h1>
          {zone && (
            <span className="font-hud-mono text-[11px] text-hud-text-faint">
              {zone.name} · {zone.status}
              {zone.paused_reason ? ` (${zone.paused_reason})` : ""}
              {status && !status.accepting_work ? " · shedding" : ""}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {zones && zones.length > 1 && (
            <select
              value={selectedZoneId ?? ""}
              onChange={(e) => selectZone(e.target.value)}
              className="rounded border border-hud-accent/20 bg-hud-panel/50 px-2 py-1 font-hud-mono text-[11px] text-hud-text"
            >
              {zones.map((z) => (
                <option key={z.id} value={z.id}>
                  {z.name}
                </option>
              ))}
            </select>
          )}
          {onExit && (
            <button
              type="button"
              onClick={onExit}
              className="rounded border border-hud-accent/20 px-2 py-1 font-hud-mono text-[11px] text-hud-text-faint"
            >
              Back to HUD
            </button>
          )}
        </div>
      </header>

      {loading ? (
        <HudPanel title="Zones">
          <HudEmptyState>Loading…</HudEmptyState>
        </HudPanel>
      ) : zones === null ? (
        <HudPanel title="Zones">
          <HudEmptyState>Backend unreachable.</HudEmptyState>
        </HudPanel>
      ) : zones.length === 0 ? (
        <HudPanel title="Zones">
          <HudEmptyState>No zones configured.</HudEmptyState>
        </HudPanel>
      ) : (
        <div className="space-y-4">
          <AgentLanes members={status?.members ?? null} tasks={tasks} now={now} />
          <div className="grid gap-4 lg:grid-cols-2">
            <ZoneBoard status={status} tasks={tasks} />
            <EventTimeline events={events} connected={connected} />
          </div>
          {status && status.held_locks.length > 0 && (
            <HudPanel title="Surface locks">
              <ul className="space-y-1">
                {status.held_locks.map((lock) => (
                  <li key={lock.surface_key} className="flex justify-between text-xs">
                    <span className="truncate font-hud-mono text-[10px] text-hud-text">
                      {lock.surface_key}
                    </span>
                    <span className="font-hud-mono text-[10px] text-hud-accent/70">
                      {lock.holder_agent}
                    </span>
                  </li>
                ))}
              </ul>
            </HudPanel>
          )}
        </div>
      )}
    </div>
  );
}
