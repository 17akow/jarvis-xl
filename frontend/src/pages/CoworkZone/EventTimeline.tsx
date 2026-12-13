// Event timeline (COWORK_ZONE.md §15): a chronological feed of zone
// events with correlation-ID drill-down.
//
// The drill-down is the point, not decoration. §13 requires that given
// any task, its correlation_id reconstructs the whole chain -- clicking
// a correlation ID here filters the feed to exactly that chain, which is
// the UI half of that requirement.

import { useState } from "react";

import type { CoworkEvent } from "../../api/cowork";
import { HudEmptyState, HudPanel } from "../../components/Hud/HudPanel";

interface EventTimelineProps {
  events: CoworkEvent[];
  connected: boolean;
}

function eventColor(eventType: string): string {
  if (eventType.endsWith("completed") || eventType.endsWith("started")) return "text-hud-good";
  if (
    eventType.endsWith("failed") ||
    eventType.endsWith("escalated") ||
    eventType.endsWith("lease_expired") ||
    eventType.endsWith("health_degraded")
  ) {
    return "text-hud-warn";
  }
  return "text-hud-text-faint";
}

function clockTime(timestamp: string): string {
  return new Date(timestamp).toLocaleTimeString(undefined, { hour12: false });
}

export function EventTimeline({ events, connected }: EventTimelineProps) {
  const [focused, setFocused] = useState<string | null>(null);
  const shown = focused === null ? events : events.filter((e) => e.correlation_id === focused);

  return (
    <HudPanel title="Timeline">
      <div className="mb-2 flex items-center justify-between border-b border-hud-border pb-2">
        <span className={`font-hud-mono text-[10px] ${connected ? "text-hud-good" : "text-hud-warn"}`}>
          {connected ? "● live" : "○ disconnected"}
        </span>
        {focused !== null && (
          <button
            type="button"
            onClick={() => setFocused(null)}
            className="font-hud-mono text-[10px] text-hud-accent underline"
          >
            clear trace {focused.slice(0, 8)}
          </button>
        )}
      </div>

      {shown.length === 0 ? (
        <HudEmptyState>
          {focused === null ? "No events yet." : "No events on this trace."}
        </HudEmptyState>
      ) : (
        <div className="max-h-72 overflow-y-auto">
          <ul className="space-y-1">
            {shown.map((event) => (
              <li key={event.event_id} className="flex items-baseline gap-2 text-xs">
                <span className="font-hud-mono text-[10px] text-hud-text-faint">
                  {clockTime(event.timestamp)}
                </span>
                <span className={`flex-1 truncate font-hud-mono text-[10px] ${eventColor(event.event_type)}`}>
                  {event.event_type}
                </span>
                <button
                  type="button"
                  title={`Filter to correlation ${event.correlation_id}`}
                  onClick={() => setFocused(event.correlation_id)}
                  className="font-hud-mono text-[10px] text-hud-accent/70 underline"
                >
                  {event.correlation_id.slice(0, 8)}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </HudPanel>
  );
}
