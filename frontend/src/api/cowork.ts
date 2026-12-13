// Client for the Cowork Zone's read-only observation surface
// (backend/api/routes.py::build_cowork_router, COWORK_ZONE.md §15).
//
// Read-only by design in Phase 0: there is no approve, no retry, no kill
// switch here, because the backend exposes none. When those command
// routes arrive they get their own functions rather than being faked
// client-side.
//
// Wire types mirror backend/api/schemas.py exactly.

import type { ApiResponse } from "./types";

const BACKEND_URL = "http://127.0.0.1:8000";
const WS_URL = "ws://127.0.0.1:8000/ws/cowork";

export interface ZoneSummary {
  id: string;
  name: string;
  status: string;
  kill_switch: boolean;
  paused_reason: string | null;
}

export interface MemberSummary {
  agent_name: string;
  capabilities: string[];
  permission_scopes: string[];
  enabled: boolean;
}

export interface SurfaceLockSummary {
  surface_key: string;
  holder_agent: string;
  acquired_at: string;
  expires_at: string;
}

export interface ZoneStatusResponse {
  zone: ZoneSummary;
  // Status -> count. Statuses absent from the map have a count of zero;
  // the backend GROUP BYs and does not emit rows for empty buckets.
  board: Record<string, number>;
  members: MemberSummary[];
  held_locks: SurfaceLockSummary[];
  accepting_work: boolean;
}

export interface TaskSummary {
  id: string;
  task_type: string;
  status: string;
  priority: number;
  attempt_count: number;
  max_attempts: number;
  correlation_id: string;
  dedupe_key: string | null;
  lease_owner: string | null;
  lease_expires_at: string | null;
  available_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface CoworkEvent {
  type: "cowork_event";
  event_id: string;
  event_type: string;
  timestamp: string;
  source: string;
  correlation_id: string;
  trace_id: string;
  version: string;
  payload: Record<string, unknown>;
}

interface ZoneListResponse {
  zones: ZoneSummary[];
}

interface ZoneTasksResponse {
  zone_id: string;
  count: number;
  tasks: TaskSummary[];
}

/** Returns null on failure, distinct from a real empty list -- so the panel
 * can say "backend unreachable" rather than implying a successful check
 * that happened to find no zones. Same convention as workflows.ts. */
export async function fetchZones(): Promise<ZoneSummary[] | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/cowork/zones`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<ZoneListResponse>;
    return envelope.data.zones;
  } catch {
    return null;
  }
}

export async function fetchZoneStatus(zoneId: string): Promise<ZoneStatusResponse | null> {
  try {
    const response = await fetch(`${BACKEND_URL}/api/v1/cowork/zones/${zoneId}/status`);
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<ZoneStatusResponse>;
    return envelope.data;
  } catch {
    return null;
  }
}

export async function fetchZoneTasks(
  zoneId: string,
  limit = 100,
): Promise<TaskSummary[] | null> {
  try {
    const response = await fetch(
      `${BACKEND_URL}/api/v1/cowork/zones/${zoneId}/tasks?limit=${limit}`,
    );
    if (!response.ok) return null;
    const envelope = (await response.json()) as ApiResponse<ZoneTasksResponse>;
    return envelope.data.tasks;
  } catch {
    return null;
  }
}

export interface CoworkEventStream {
  close: () => void;
}

/** Subscribes to the live zone event stream.
 *
 * Reconnects on drop with a fixed delay: the panel is a long-lived
 * dashboard, and a backend restart during development should not require
 * a page reload to get the timeline back. Unknown message types are
 * ignored rather than throwing, the same forward-compatibility the chat
 * socket relies on -- a later phase adding channel.* or content.* events
 * to this stream must not break a client built today. */
export function openCoworkEvents(
  onEvent: (event: CoworkEvent) => void,
  onStatusChange?: (connected: boolean) => void,
): CoworkEventStream {
  let socket: WebSocket | null = null;
  let retryTimer: number | null = null;
  let closed = false;

  function connect(): void {
    if (closed) return;
    socket = new WebSocket(WS_URL);

    socket.onopen = () => onStatusChange?.(true);

    socket.onmessage = (message: MessageEvent<string>) => {
      try {
        const parsed = JSON.parse(message.data) as { type?: string };
        if (parsed.type === "cowork_event") {
          onEvent(parsed as CoworkEvent);
        }
        // Any other type is ignored on purpose -- see the doc comment.
      } catch {
        // A malformed frame is dropped rather than tearing down a live
        // stream over one bad message.
      }
    };

    socket.onclose = () => {
      onStatusChange?.(false);
      if (closed) return;
      retryTimer = window.setTimeout(connect, 2000);
    };

    socket.onerror = () => socket?.close();
  }

  connect();

  return {
    close: () => {
      closed = true;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      socket?.close();
    },
  };
}
