// Client for the Phase 5 automation visibility surface
// (backend/api/routes.py::build_workflow_router). Phase 6 used only the
// notifications half (voice's once-per-session spoken summary); Phase 7's
// HUD is the first consumer of the full workflow list too, for its
// automation region.

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";

export interface NotificationItem {
  id: string;
  workflow_id: string;
  run_id: string | null;
  kind: string;
  message: string;
  created_at: string;
}

interface NotificationsResponse {
  count: number;
  notifications: NotificationItem[];
}

export interface WorkflowSummary {
  id: string;
  name: string;
  status: string;
  enabled: boolean;
  next_run_at: number | null;
  last_run_at: string | null;
}

interface WorkflowListResponse {
  workflows: WorkflowSummary[];
}

/** Never throws -- a notification-fetch failure just means voice mode says
 * nothing extra this session, not a crash. */
export async function fetchPendingNotifications(): Promise<NotificationItem[]> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/workflows/notifications`);
    if (!response.ok) return [];
    const envelope = (await response.json()) as ApiResponse<NotificationsResponse>;
    return envelope.data.notifications;
  } catch {
    return [];
  }
}

/** Returns null on failure (distinct from a real empty list) -- so the HUD
 * can show "backend unreachable" rather than falsely implying a
 * successful check that just happened to find zero workflows. */
export async function fetchWorkflows(): Promise<WorkflowSummary[] | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/workflows`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<WorkflowListResponse>;
    return envelope.data.workflows;
  } catch {
    return null;
  }
}
