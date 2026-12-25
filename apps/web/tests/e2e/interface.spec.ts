import { expect, test } from "@playwright/test";

import { openDemo } from "./helpers";

const PAGES = ["/", "/docs", "/app", "/app/requests", "/app/analytics", "/app/alerts", "/app/playground", "/app/lab", "/app/keys", "/app/providers", "/app/routing", "/app/budgets", "/app/limits", "/app/team", "/app/settings"];

test("every page loads without errors and fits a phone", async ({ page }) => {
  const problems: string[] = [];
  await openDemo(page);
  page.on("console", (m) => { if (m.type() === "error") problems.push(`${page.url()}: ${m.text()}`); });
  page.on("pageerror", (e) => problems.push(`${page.url()}: ${e.message}`));
  await page.setViewportSize({ width: 375, height: 812 });
  // Aliases can be long, and a row must cut them short instead of widening the page.
  await page.route("**/requests?limit=9", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const item of body.items) item.requested_model = `relay/${"long-alias-".repeat(8)}`;
    await route.fulfill({ response, json: body });
  });
  for (const path of PAGES) {
    await page.goto(path);
    await expect(page.locator("h1")).toBeVisible();
    await expect(page.getByRole("status", { name: "Loading" })).toHaveCount(0);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (overflow > 0) problems.push(`${path} is ${overflow}px too wide`);
  }
  expect(problems).toEqual([]);
});

test("the command palette navigates and changes the theme", async ({ page }) => {
  await openDemo(page);
  await page.keyboard.press("Control+k");
  await page.keyboard.type("light theme");
  await page.keyboard.press("Enter");
  await expect(page.locator("html")).toHaveClass(/light/);
  await page.keyboard.press("Control+k");
  await page.keyboard.type("budgets");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Budgets", exact: true })).toBeVisible();
});

test("teams are switched, and logs filtered and exported", async ({ page }) => {
  await openDemo(page);
  await page.getByRole("button", { name: /^Team: / }).click();
  await page.getByRole("menuitemradio", { name: "Acme Research" }).click();
  await expect(page.getByRole("button", { name: "Team: Acme Research. Switch team" })).toBeVisible();
  await page.goto("/app/requests?range=30d");
  await page.getByLabel("Status", { exact: true }).selectOption("error");
  await expect(page).toHaveURL(/status=error/);
  await expect(page.getByRole("row").nth(1)).toContainText("Error");
  await page.getByRole("button", { name: "Latency" }).click();
  await expect(page).toHaveURL(/sort=latency_ms/);
  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Export CSV" }).click()]);
  expect(download.suggestedFilename()).toMatch(/\.csv$/);
});

test("the landing page replays a chosen failure", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Open circuit" }).click();
  await expect(page.getByRole("img", { name: /OpenAI \(simulated\): Skipped/ })).toBeVisible();
  await expect(page.getByRole("button", { name: "Launch demo" })).toBeEnabled();
});

test("the overview says whether requests are served, and the sidebar hides and stays hidden", async ({ page }) => {
  await openDemo(page);
  await expect(page.getByRole("status").filter({ hasText: "Gateway healthy" })).toBeVisible();
  await page.getByRole("button", { name: "Hide sidebar" }).click();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeHidden();
  await page.reload();
  await page.getByRole("button", { name: "Show sidebar" }).click();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
});

test("a phone navigates from the menu", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await openDemo(page);
  await page.getByRole("button", { name: "Open navigation" }).click();
  await page.getByRole("dialog").getByRole("link", { name: "Budgets" }).click();
  await expect(page.getByRole("heading", { name: "Budgets", exact: true })).toBeVisible();
  await expect(page.getByRole("dialog")).toBeHidden();
});
