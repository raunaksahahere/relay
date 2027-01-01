import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

import { openDemo } from "./helpers";

// Runs after the other specs (see playwright.config.ts). They create and delete budgets and
// policies in the same demo team, so a page listing one could ask for it just after it went.

const PAGES = ["/", "/docs", "/app", "/app/start", "/app/cli", "/app/requests", "/app/sessions", "/app/sessions?tab=projects", "/app/sessions?tab=imported", "/app/analytics", "/app/analytics?view=costs", "/app/alerts", "/app/playground", "/app/prompts", "/app/prompts?tab=experiments", "/app/lab", "/app/keys", "/app/providers", "/app/providers/new", "/app/providers/openai-sim", "/app/providers/openai-sim?tab=models", "/app/routing", "/app/routing?view=simulations", "/app/guardrails", "/app/tools", "/app/budgets", "/app/limits", "/app/policy", "/app/team", "/app/settings"];

test("every page loads without errors, fits a phone and passes axe", async ({ page }) => {
  test.setTimeout(120_000); // axe reads every page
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
    const { violations } = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).analyze();
    problems.push(...violations.map((v) => `${path}: ${v.id} at ${v.nodes.map((n) => n.target.join(" ")).slice(0, 3).join(", ")}`));
  }
  expect(problems).toEqual([]);
});
