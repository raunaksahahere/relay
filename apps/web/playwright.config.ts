import { defineConfig, devices } from "@playwright/test";

const desktop = { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } };

/** Runs against a stack that is already up with demo data (`make demo`). */
export default defineConfig({
  testDir: "tests/e2e",
  timeout: 45_000,
  expect: { timeout: 10_000 },
  workers: process.env.CI ? 2 : 4,
  retries: 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: { baseURL: process.env.E2E_BASE_URL ?? "http://localhost:3000", trace: "retain-on-failure", permissions: ["clipboard-read", "clipboard-write"] },
  projects: [
    { name: "chromium", testIgnore: "pages.spec.ts", use: desktop },
    { name: "pages", testMatch: "pages.spec.ts", dependencies: ["chromium"], use: desktop },
  ],
});
