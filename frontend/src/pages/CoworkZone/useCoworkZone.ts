// State for the Cowork Zone panel: polled REST for the board's shape,
// live WebSocket for the timeline (COWORK_ZONE.md §15).
//
// Why both. The board is the state of record and the API is the honest
// read of it; the event stream is a narration of changes. Rendering the
// board FROM events would drift the moment a frame is dropped (the
// backend's queue sheds oldest-first under load, deliberately), and
// polling alone would make the timeline lossy and laggy. So: events
// drive the timeline and trigger an immediate re-fetch, and a slow poll
// underneath guarantees the board is correct even if every frame is lost.

import { useCallback, useEffect, useRef, useState } from "react";

import {
  fetchZoneStatus,
  fetchZoneTasks,
  fetchZones,
  openCoworkEvents,
  type CoworkEvent,
  type TaskSummary,
  type ZoneStatusResponse,
  type ZoneSummary,
} from "../../api/cowork";

// Slow, because the event stream already covers liveness. This interval
// is the correctness backstop, not the update mechanism.
const POLL_INTERVAL_MS = 5000;
const MAX_TIMELINE_EVENTS = 200;

export interface CoworkZoneState {
  zones: ZoneSummary[] | null;
  selectedZoneId: string | null;
  selectZone: (zoneId: string) => void;
  status: ZoneStatusResponse | null;
  tasks: TaskSummary[] | null;
  events: CoworkEvent[];
  connected: boolean;
  loading: boolean;
}

export function useCoworkZone(): CoworkZoneState {
  const [zones, setZones] = useState<ZoneSummary[] | null>(null);
  const [selectedZoneId, setSelectedZoneId] = useState<string | null>(null);
  const [status, setStatus] = useState<ZoneStatusResponse | null>(null);
  const [tasks, setTasks] = useState<TaskSummary[] | null>(null);
  const [events, setEvents] = useState<CoworkEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const [loading, setLoading] = useState(true);

  // Latest-ref so the WS effect binds once rather than reconnecting every
  // time the selected zone changes -- same pattern as usePoll.
  const zoneIdRef = useRef<string | null>(null);
  zoneIdRef.current = selectedZoneId;

  const refresh = useCallback(async (zoneId: string | null): Promise<void> => {
    if (zoneId === null) return;
    const [nextStatus, nextTasks] = await Promise.all([
      fetchZoneStatus(zoneId),
      fetchZoneTasks(zoneId),
    ]);
    setStatus(nextStatus);
    setTasks(nextTasks);
  }, []);

  // Discover zones once, and select the first.
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const found = await fetchZones();
      if (cancelled) return;
      setZones(found);
      if (found && found.length > 0) setSelectedZoneId((current) => current ?? found[0].id);
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Poll the selected zone.
  useEffect(() => {
    if (selectedZoneId === null) return;
    let cancelled = false;
    void refresh(selectedZoneId);
    const id = window.setInterval(() => {
      if (!cancelled) void refresh(selectedZoneId);
    }, POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [selectedZoneId, refresh]);

  // Live event stream, bound once for the panel's lifetime.
  useEffect(() => {
    const stream = openCoworkEvents(
      (event) => {
        setEvents((current) => [event, ...current].slice(0, MAX_TIMELINE_EVENTS));
        // An event means the board just changed; re-fetch rather than
        // mutating local state from the payload, so the API stays the
        // single source of truth for what the board contains.
        void refresh(zoneIdRef.current);
      },
      (isConnected) => setConnected(isConnected),
    );
    return () => stream.close();
  }, [refresh]);

  return {
    zones,
    selectedZoneId,
    selectZone: setSelectedZoneId,
    status,
    tasks,
    events,
    connected,
    loading,
  };
}
