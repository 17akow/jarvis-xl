// Memory activity region (Phase 7 Task 2): the real recall_facts data,
// polled read-only via GET /api/v1/memory/recent -- no new memory
// capability, just a REST mirror of what the tool already returns.

import type { RecentFact } from "../../api/memory";
import { HudEmptyState, HudPanel } from "./HudPanel";

export function MemoryPanel({ facts }: { facts: RecentFact[] | null }) {
  return (
    <HudPanel title="Memory">
      {facts === null ? (
        <HudEmptyState>Backend unreachable.</HudEmptyState>
      ) : facts.length === 0 ? (
        <HudEmptyState>No facts remembered yet.</HudEmptyState>
      ) : (
        <ul className="space-y-1">
          {facts.map((fact) => (
            <li key={`${fact.subject}-${fact.created_at}`} className="text-xs">
              <span className="text-hud-text-dim">{fact.subject}:</span>{" "}
              <span className="text-hud-text">{fact.value}</span>
            </li>
          ))}
        </ul>
      )}
    </HudPanel>
  );
}
