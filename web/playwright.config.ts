import { defineConfig } from "@playwright/test";

// The end-to-end tests are started by tests/integration/test_web_e2e.py, which runs a REAL pgv server
// (real PostgreSQL) and passes its address in PGV_E2E_URL.
export default defineConfig({
  testDir: "./e2e",
  timeout: 60_000,
  use: { baseURL: process.env.PGV_E2E_URL, headless: true },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
  reporter: [["list"]],
});
