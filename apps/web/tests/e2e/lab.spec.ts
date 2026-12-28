import { expect, type Page, test } from "@playwright/test";

import { openDemo } from "./helpers";

// All of these share the sandbox of the demo team.
test.describe.configure({ mode: "serial" });

const run = async (page: Page, name: RegExp) => {
  await page.getByRole("button", { name }).click();
  await expect(page.getByRole("button", { name })).toBeEnabled({ timeout: 30_000 });
};

test.beforeEach(async ({ page }) => {
  await openDemo(page);
  await page.goto("/app/lab");
  await expect(page.getByText("Live events")).toBeVisible();
});

test("a provider that times out is replaced by the next one", async ({ page }) => {
  await run(page, /^Primary provider timeout/);
  const result = page.getByTestId("lab-result");
  await expect(result).toContainText("Saved: a second provider answered");
  await expect(result).toContainText("anthropic-sim");
  await expect(page.getByRole("img", { name: /OpenAI \(simulated\): Failed.*Anthropic \(simulated\): Answered/ })).toBeVisible();
  await result.getByRole("button", { name: "Replay trace" }).click();
  await expect(page.getByText("Replayed events")).toBeVisible();
  await page.getByRole("button", { name: "Back to live" }).click();
});

test("a circuit opens, is probed, and closes again", async ({ page }) => {
  await run(page, /^Circuit breaker opening/);
  await expect(page.getByRole("img", { name: /OpenAI \(simulated\): Skipped, circuit open/ })).toBeVisible();
  await run(page, /^Half-open recovery/);
  await expect(page.getByRole("img", { name: /OpenAI \(simulated\): Answered, circuit closed/ })).toBeVisible();
});

test("a fault can be injected by hand, and traffic paused", async ({ page }) => {
  await page.getByRole("button", { name: "Reset" }).click();
  await page.getByLabel("Fault", { exact: true }).selectOption("http_500");
  await page.getByRole("button", { name: "Inject fault" }).click();
  await expect(page.getByText(/Fault injected: openai-sim/)).toBeVisible();
  await page.getByRole("button", { name: "Send one request" }).click();
  await expect(page.getByTestId("lab-result")).toContainText("Saved: a second provider answered");
  await page.getByRole("button", { name: "Start traffic" }).click();
  await expect(page.getByText(/Continuous traffic/)).toBeVisible();
  await page.getByRole("button", { name: "Pause traffic" }).click();
  await expect(page.getByText("Traffic paused")).toBeVisible();
  await page.getByRole("button", { name: "Reset" }).click();
});

test("an image goes only to a provider that takes it, and a Responses stream can break", async ({ page }) => {
  const result = page.getByTestId("lab-result");
  await run(page, /^Image the primary cannot read/);
  await expect(result).toContainText("First provider answered");
  await expect(result).toContainText("anthropic-sim");
  await run(page, /^No model for the image/);
  await expect(result).toContainText("Refused before any provider was called");
  await run(page, /^Responses API fallback/);
  await expect(result).toContainText("Saved: a second provider answered");
  await run(page, /^Responses stream interruption/);
  await expect(result).toContainText("Lost midway");
  await page.getByRole("button", { name: "Reset" }).click();
});
