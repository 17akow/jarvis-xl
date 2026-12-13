// Knowledge activity region (Phase 7 Task 2): real document/chunk counts
// from KnowledgeManager.status()/health(), via GET /api/v1/knowledge/summary.
// Knowledge has no "recent chunks" query (only search-by-query), so this is
// deliberately a summary, not an activity feed -- see Phase 7 design report.

import type { KnowledgeSummary } from "../../api/knowledge";
import { HudEmptyState, HudPanel } from "./HudPanel";

export function KnowledgePanel({ summary }: { summary: KnowledgeSummary | null }) {
  return (
    <HudPanel title="Knowledge">
      {summary === null ? (
        <HudEmptyState>Backend unreachable.</HudEmptyState>
      ) : summary.total_documents === 0 ? (
        <HudEmptyState>No documents ingested yet.</HudEmptyState>
      ) : (
        <div className="grid grid-cols-3 gap-2 text-center">
          <div>
            <p className="font-hud-mono text-lg text-hud-text">{summary.total_documents}</p>
            <p className="text-[10px] text-hud-text-faint uppercase">Docs</p>
          </div>
          <div>
            <p className="font-hud-mono text-lg text-hud-text">{summary.total_chunks}</p>
            <p className="text-[10px] text-hud-text-faint uppercase">Chunks</p>
          </div>
          <div>
            <p className="font-hud-mono text-lg text-hud-text">{summary.pending_embeddings}</p>
            <p className="text-[10px] text-hud-text-faint uppercase">Pending</p>
          </div>
        </div>
      )}
    </HudPanel>
  );
}
