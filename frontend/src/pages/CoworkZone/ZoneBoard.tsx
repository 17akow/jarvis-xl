// The live board (COWORK_ZONE.md §15): task counts by status, and the
// tasks themselves.
//
// Read-only in Phase 0 -- §15 also specifies retry/cancel/escalate
// actions on this list, and they are absent because the backend exposes
// no command routes yet. A button that cannot do what it says is worse
// than no button.

import type { TaskSummary, ZoneStatusResponse } from "../../api/cowork";
import { HudEmptyState, HudPanel } from "../../components/Hud/HudPanel";

interface ZoneBoardProps {
  status: ZoneStatusResponse | null;
  tasks: TaskSummary[] | null;
}

// Board order, not alphabetical -- the lifecycle reads left to right.
const STATUS_ORDER = [
  "created",
  "queued",
  "leased",
  "running",
  "completed",
  "failed",
  "escalated",
] as const;

function statusColor(status: string): string {
  if (status === "completed") return "text-hud-good";
  if (status === "failed" || status === "escalated") return "text-hud-warn";
  if (status === "running" || status === "leased") return "text-hud-accent";
  return "text-hud-text-faint";
}

export function ZoneBoard({ status, tasks }: ZoneBoardProps) {
  return (
    <HudPanel title="Board">
      <div className="mb-2 flex flex-wrap gap-x-3 gap-y-1 border-b border-hud-border pb-2">
        {STATUS_ORDER.map((name) => (
          <span key={name} className="font-hud-mono text-[10px]">
            <span className="text-hud-text-faint">{name} </span>
            <span className={statusColor(name)}>{status?.board[name] ?? 0}</span>
          </span>
        ))}
      </div>

      {tasks === null ? (
        <HudEmptyState>Backend unreachable.</HudEmptyState>
      ) : tasks.length === 0 ? (
        <HudEmptyState>Board is empty.</HudEmptyState>
      ) : (
        <div className="max-h-64 overflow-y-auto">
          <ul className="space-y-1">
            {tasks.map((task) => (
              <li key={task.id} className="flex items-center justify-between gap-2 text-xs">
                <span className="truncate font-hud-mono text-[10px] text-hud-text-faint">
                  {task.id.slice(0, 8)}
                </span>
                <span className="flex-1 truncate text-hud-text">{task.task_type}</span>
                {task.attempt_count > 1 && (
                  <span className="font-hud-mono text-[10px] text-hud-warn">
                    ×{task.attempt_count}
                  </span>
                )}
                <span className={`font-hud-mono text-[10px] ${statusColor(task.status)}`}>
                  {task.status}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </HudPanel>
  );
}
