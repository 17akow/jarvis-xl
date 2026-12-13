// Client for GET /api/v1/memory/recent (Phase 7) -- a read-only REST
// mirror of what the recall_facts TOOL already returns; the HUD's
// memory-activity region, not a new capability.

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";

export interface RecentFact {
  subject: string;
  value: string;
  confidence: number;
  source: string;
  created_by: string;
  created_at: string;
}

/** Returns null on failure (distinct from a real empty list) -- so the HUD
 * can show "backend unreachable" rather than falsely implying a
 * successful check that just happened to find no facts. */
export async function fetchRecentFacts(): Promise<RecentFact[] | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/memory/recent`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<{ facts: RecentFact[] }>;
    return envelope.data.facts;
  } catch {
    return null;
  }
}
