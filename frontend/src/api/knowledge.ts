// Client for GET /api/v1/knowledge/summary (Phase 7) -- a read-only
// mirror of KnowledgeManager.status()/health(), both of which already
// existed; the HUD's knowledge-activity region.

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";

export interface KnowledgeSummary {
  total_documents: number;
  total_chunks: number;
  pending_embeddings: number;
  status: string;
}

/** Returns null on failure -- an honest "unavailable" empty state. */
export async function fetchKnowledgeSummary(): Promise<KnowledgeSummary | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/knowledge/summary`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<KnowledgeSummary>;
    return envelope.data;
  } catch {
    return null;
  }
}
