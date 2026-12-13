import { defineConfig } from "vitest/config";

// Deliberately separate from vite.config.ts (which Tauri's dev/build
// commands depend on) so adding a test runner never risks touching that
// file. Phase 6's only frontend logic worth unit-testing without a browser
// was the fail-secure voice-approval word mapping (src/api/voice.ts).
// Phase 7 adds jsdom + Testing Library so the HUD's empty-state renders
// are ALSO actually verifiable, per the same "never report a check as
// passing without running it" rule -- jsdom is a superset of what the
// plain-function tests need, so this is a safe upgrade, not a rewrite.
export default defineConfig({
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    setupFiles: ["./src/test-setup.ts"],
  },
});
