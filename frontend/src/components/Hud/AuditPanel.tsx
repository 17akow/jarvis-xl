// Audit trail region (Phase 7 Task 2): real entries from the existing
// HMAC-chained log, via GET /api/v1/audit/recent -- read_recent_entries
// strips entry_hash/prev_hash before this ever reaches the browser, and
// AuditLog.record() already redacts secrets at write time. Read-only,
// no verification controls here (that's verify_audit_chain's job, a
// separate concern from displaying recent activity).

import type { AuditEntry } from "../../api/audit";
import { HudEmptyState, HudPanel } from "./HudPanel";

function outcomeColor(outcome: string): string {
  if (outcome === "success") return "text-hud-good";
  if (outcome === "denied" || outcome === "refused") return "text-hud-warn";
  return "text-hud-bad";
}

export function AuditPanel({ entries }: { entries: AuditEntry[] | null }) {
  return (
    <HudPanel title="Audit Trail" className="max-h-64 overflow-y-auto">
      {entries === null ? (
        <HudEmptyState>Backend unreachable.</HudEmptyState>
      ) : entries.length === 0 ? (
        <HudEmptyState>No audited actions yet.</HudEmptyState>
      ) : (
        <ul className="space-y-1">
          {entries.map((entry, i) => (
            <li key={`${entry.timestamp}-${i}`} className="text-xs">
              <span className="text-hud-text-faint">{entry.timestamp.slice(11, 19)}</span>{" "}
              <span className="text-hud-text">{entry.tool}</span>
              <span className="text-hud-text-dim">.{entry.operation}</span>{" "}
              <span className={outcomeColor(entry.outcome)}>{entry.outcome}</span>
            </li>
          ))}
        </ul>
      )}
    </HudPanel>
  );
}
