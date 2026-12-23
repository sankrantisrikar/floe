import { defineConfig } from "@playwright/test";

// Runs the built explorer against the real API on a throwaway table directory,
// and the static replay from its own folder. Build both first: `make e2e`.
export default defineConfig({
  testDir: "e2e",
  timeout: 60_000,
  workers: 1,
  reporter: "list",
  use: { viewport: { width: 1280, height: 800 } },
  projects: [
    { name: "live", testMatch: "live.spec.ts", use: { baseURL: "http://127.0.0.1:8741" } },
    { name: "replay", testMatch: "replay.spec.ts", use: { baseURL: "http://127.0.0.1:8742" } },
  ],
  webServer: [
    {
      command: "uv run --group api uvicorn api.app:app --host 127.0.0.1 --port 8741",
      cwd: "..",
      env: { FLOE_DEMO_DIR: "/tmp/floe-e2e" },
      url: "http://127.0.0.1:8741/api/datasets",
    },
    {
      command: "python3 -m http.server 8742 --bind 127.0.0.1 --directory dist-replay",
      url: "http://127.0.0.1:8742/index.html",
    },
  ],
});
