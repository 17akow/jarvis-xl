import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";

// Tauri expects a fixed, predictable dev-server port (tauri.conf.json's
// build.devUrl points at it) and needs the terminal it owns left alone.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  clearScreen: false,
  server: {
    port: 1420,
    strictPort: true,
    watch: {
      // Don't restart the dev server on changes to the Rust side.
      ignored: ["**/src-tauri/**"],
    },
  },
});
