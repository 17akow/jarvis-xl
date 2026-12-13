// Automation region (Phase 7 Task 2): the real Phase 5 workflow list +
// unattended-run notifications, polled. An overnight refusal shows up
// here exactly as backend/managers/workflow_manager.py recorded it.

import type { NotificationItem, WorkflowSummary } from "../../api/workflows";
import { HudEmptyState, HudPanel } from "./HudPanel";

interface AutomationPanelProps {
  workflows: WorkflowSummary[] | null;
  notifications: NotificationItem[] | null;
}

function statusColor(status: string): string {
  if (status === "approved") return "text-hud-good";
  if (status === "needs_reapproval" || status === "pending_approval") return "text-hud-warn";
  return "text-hud-text-faint";
}

export function AutomationPanel({ workflows, notifications }: AutomationPanelProps) {
  return (
    <HudPanel title="Automation">
      {workflows === null ? (
        <HudEmptyState>Backend unreachable.</HudEmptyState>
      ) : workflows.length === 0 ? (
        <HudEmptyState>No workflows created yet.</HudEmptyState>
      ) : (
        <ul className="space-y-1">
          {workflows.map((w) => (
            <li key={w.id} className="flex items-center justify-between text-xs">
              <span className="truncate text-hud-text">{w.name}</span>
              <span className={`font-hud-mono ${statusColor(w.status)}`}>{w.status}</span>
            </li>
          ))}
        </ul>
      )}

      {notifications && notifications.length > 0 && (
        <div className="mt-2 space-y-1 border-t border-hud-border pt-2">
          {notifications.map((n) => (
            <p key={n.id} className="text-xs text-hud-warn">
              ⚠ {n.message}
            </p>
          ))}
        </div>
      )}
    </HudPanel>
  );
}
