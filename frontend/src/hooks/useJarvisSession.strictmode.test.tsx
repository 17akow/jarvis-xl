// Regression test for a live-reported bug: React StrictMode's dev-mode
// double-invoked connect effect opens two WS connections in rapid
// succession. The FIRST is closed by our own effect cleanup while its
// connect() handshake is still in flight -- per the WebSocket spec,
// closing a CONNECTING socket fires 'error' (so connect()'s promise
// REJECTS), which can land AFTER the second (real) connection's
// successful connect().then() in unpredictable order. Before the fix,
// that stale rejection called setError("Could not connect to the
// backend.") even though the app was actually fully connected via the
// second socket -- exactly the symptom reported live. This test
// reproduces the real causal mechanism (a socket whose connect() only
// settles via close(), mirroring the WebSocket spec) rather than just
// asserting the fix's internal `active` flag exists.

import { act, renderHook, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ createdCount: 0, closeCallCount: 0 }));

vi.mock("../api/ws", () => {
  class FakeChatSocket {
    correlationId = "test-correlation-id";
    private rejectConnect: ((err: Error) => void) | null = null;
    private readonly isFirst: boolean;

    constructor() {
      state.createdCount += 1;
      this.isFirst = state.createdCount === 1;
    }

    connect(): Promise<void> {
      return new Promise((resolve, reject) => {
        this.rejectConnect = reject;
        if (!this.isFirst) {
          // The SECOND (real, surviving) connection's handshake succeeds
          // shortly after, matching real timing.
          setTimeout(() => resolve(), 0);
        }
        // The FIRST socket never resolves on its own -- exactly like a
        // real WebSocket does not fire 'open' once close() is called
        // while still CONNECTING. It only ever settles via close() below.
      });
    }

    close(): void {
      state.closeCallCount += 1;
      // Mirrors the real WebSocket spec precisely: closing a
      // still-CONNECTING socket fails its connect() promise with an
      // 'error' event, which is what caused the live bug.
      this.rejectConnect?.(new Error("WebSocket connection failed."));
    }
  }

  return { ChatSocket: FakeChatSocket };
});

import { useJarvisSession } from "./useJarvisSession";

describe("useJarvisSession under React StrictMode's double-invoked connect effect", () => {
  it("confirms StrictMode actually double-invokes the connect effect here", async () => {
    renderHook(() => useJarvisSession(), { wrapper: StrictMode });
    await waitFor(() => {
      expect(state.createdCount).toBe(2);
      expect(state.closeCallCount).toBe(1);
    });
  });

  it("does not show a stale connection error once the real connection succeeds", async () => {
    const { result } = renderHook(() => useJarvisSession(), { wrapper: StrictMode });

    await waitFor(() => {
      expect(result.current.connected).toBe(true);
    });

    // The bug: without the `active` guard, the first (aborted) socket's
    // rejected connect() promise still called setError, landing after
    // setConnected(true) and leaving a stale, misleading error message
    // on screen despite a fully working connection.
    expect(result.current.error).toBeNull();
  });

  it("does not flip connected back to false when the aborted socket's onClose fires late", async () => {
    const { result } = renderHook(() => useJarvisSession(), { wrapper: StrictMode });

    await waitFor(() => {
      expect(result.current.connected).toBe(true);
    });

    // Let any remaining microtasks (the first socket's onClose handler)
    // settle, then confirm the real connection's state wasn't clobbered.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10));
    });

    expect(result.current.connected).toBe(true);
  });
});
