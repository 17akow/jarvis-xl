// System vitals (Phase 7 Task 2): real GET /health data, polled -- every
// status shown exactly as reported, never faked. Claude with no
// configured key shows "unhealthy" honestly, not a green dot; a manager
// absent from this wiring is simply not in the list (see backend/api/
// routes.py's build_health_router docstring), never fabricated as healthy.

import type { HealthData } from "../../api/health";
import { HudEmptyState, HudPanel } from "./HudPanel";

function dotColor(status: string): string {
  if (status === "healthy") return "bg-hud-good";
  if (status === "degraded") return "bg-hud-warn";
  return "bg-hud-bad";
}

function Row({ name, status }: { name: string; status: string }) {
  return (
    <div className="flex items-center justify-between py-0.5 text-xs">
      <span className="text-hud-text-dim capitalize">{name}</span>
      <span className="flex items-center gap-1.5">
        <span className={`h-1.5 w-1.5 rounded-full ${dotColor(status)}`} />
        <span className="font-hud-mono text-hud-text">{status}</span>
      </span>
    </div>
  );
}

export function VitalsPanel({ health }: { health: HealthData | null }) {
  return (
    <HudPanel title="System Vitals">
      {!health ? (
        <HudEmptyState>Backend unreachable.</HudEmptyState>
      ) : (
        <div className="space-y-0.5">
          {Object.entries(health.services).map(([name, status]) => (
            <Row key={name} name={name} status={status} />
          ))}
          {Object.entries(health.managers).map(([name, status]) => (
            <Row key={name} name={name} status={status} />
          ))}
        </div>
      )}
    </HudPanel>
  );
}
