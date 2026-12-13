// Client for the enriched GET /health (Phase 7) -- backend/api/routes.py's
// build_health_router now reports every Manager's OWN health() alongside
// LLM provider health. The HUD's vitals region polls this; NO status here
// is ever fabricated -- a manager or provider absent/unhealthy shows that
// honestly (e.g. Claude with no configured key reports "unhealthy", never
// a faked green).

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";

export interface HealthData {
  status: string;
  services: Record<string, string>;
  managers: Record<string, string>;
}

/** Returns null on failure -- the HUD shows an honest "unreachable" vitals
 * state rather than crashing or faking a status. */
export async function fetchHealth(): Promise<HealthData | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/health`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<HealthData>;
    return envelope.data;
  } catch {
    return null;
  }
}
