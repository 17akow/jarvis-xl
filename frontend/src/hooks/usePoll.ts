// A tiny generic polling hook (Phase 7) -- the HUD's vitals/automation/
// memory/knowledge/audit regions all just periodically re-fetch a
// read-only endpoint and render whatever came back, including an honest
// "nothing yet" empty state. No caching, no dedup, no fabricated data
// between polls -- deliberately minimal (PROJECT_RULES §21).

import { useEffect, useRef, useState } from "react";

export interface PollResult<T> {
  data: T;
  loading: boolean;
}

export function usePoll<T>(fetchFn: () => Promise<T>, intervalMs: number): PollResult<T | null> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  // Latest-ref indirection so the interval effect binds ONCE, per the same
  // pattern used elsewhere in this codebase (useJarvisSession), rather
  // than restarting the interval whenever the caller passes a new
  // (structurally identical) closure.
  const fetchRef = useRef(fetchFn);
  fetchRef.current = fetchFn;

  useEffect(() => {
    let cancelled = false;
    async function tick(): Promise<void> {
      const result = await fetchRef.current();
      if (!cancelled) {
        setData(result);
        setLoading(false);
      }
    }
    void tick();
    const id = window.setInterval(() => void tick(), intervalMs);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [intervalMs]);

  return { data, loading };
}
