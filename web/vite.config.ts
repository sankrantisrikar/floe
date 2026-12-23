import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `vite build` makes the live explorer, served by the API.
// `vite build --mode replay` makes a static site that plays back web/replay/replay.json.
// In development the API runs on :8000 (make api); Vite proxies /api to it.
export default defineConfig(({ mode }) => ({
  plugins: [react()],
  base: mode === "replay" ? "./" : "/",
  publicDir: mode === "replay" ? "replay" : false,
  build: { outDir: mode === "replay" ? "dist-replay" : "dist" },
  server: {
    port: 5173,
    proxy: { "/api": { target: "http://127.0.0.1:8000", ws: true } },
  },
}));
