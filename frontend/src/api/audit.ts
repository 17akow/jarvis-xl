// Client for GET /api/v1/audit/recent (Phase 7) -- a read-only view over
// the existing HMAC-chained audit log (backend/security/audit.py),
// already secret-redacted at write time. The HUD's audit-trail region.

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";

export interface AuditEntry {
  timestamp: string;
  tool: string;
  operation: string;
  decision: string;
  outcome: string;
  target: string;
  reason: string;
  component: string;
}

/** Returns null on failure (distinct from a real empty list) -- so the HUD
 * can show "backend unreachable" rather than falsely implying a
 * successful check that just happened to find no audited actions. */
export async function fetchRecentAuditEntries(limit = 20): Promise<AuditEntry[] | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/audit/recent?limit=${limit}`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<{ entries: AuditEntry[] }>;
    return envelope.data.entries;
  } catch {
    return null;
  }
}
