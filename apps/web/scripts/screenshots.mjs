// Takes the screenshots in docs/screenshots and on the landing page from the running demo stack.
import { chromium } from "@playwright/test";

const base = process.env.E2E_BASE_URL ?? "http://localhost:3000";
const out = new URL("../../../docs/screenshots/", import.meta.url).pathname;
const pub = new URL("../public/", import.meta.url).pathname;

const browser = await chromium.launch();
async function session(colorScheme, viewport = { width: 1440, height: 900 }) {
  const context = await browser.newContext({ viewport, baseURL: base });
  await context.addInitScript((theme) => localStorage.setItem("theme", theme), colorScheme);
  const page = await context.newPage();
  await page.goto("/signin");
  await page.getByRole("button", { name: "Open the demo account" }).click();
  await page.waitForURL("**/app");
  return page;
}
const settle = (page) => page.waitForLoadState("load").then(() => page.waitForTimeout(1800));

async function shot(page, path, name, prepare) {
  await page.goto(path);
  await settle(page);
  if (prepare) await prepare(page);
  await page.screenshot({ path: `${out}${name}.png` });
}

const dark = await session("dark");
await shot(dark, "/app?range=7d", "overview");
await dark.screenshot({ path: `${pub}dashboard-dark.png` });
await dark.setViewportSize({ width: 1440, height: 1240 });
await shot(dark, "/app/lab", "failover-lab", async (page) => {
  await page.getByRole("button", { name: /^Primary provider timeout/ }).click();
  await page.getByText("Saved: a second provider answered").waitFor();
  await page.getByRole("button", { name: "Send one request" }).and(page.locator(":enabled")).waitFor();
  await page.waitForTimeout(500);
});
await dark.setViewportSize({ width: 1440, height: 900 });
await shot(dark, "/app/requests?range=7d&fallback=true&status=success", "request-detail", async (page) => {
  await page.getByRole("row", { name: /Open request/ }).first().click();
  await page.getByRole("tab", { name: "Routing" }).click();
  await page.waitForTimeout(700);
});
await shot(dark, "/app/routing", "routing");
await shot(dark, "/app/budgets", "budgets");
await shot(dark, "/app/guardrails", "guardrails", async (page) => {
  await page.getByRole("button", { name: "Create rule" }).first().click();
  await page.getByLabel("Name").fill("No personal data");
  await page.getByLabel("Try it").fill("Refund 4111 1111 1111 1111 to ann@example.com");
  await page.getByRole("button", { name: "Check sample" }).click();
  await page.getByText("Refund [CARD] to [EMAIL]").waitFor();
  await page.waitForTimeout(400);
});
await shot(dark, "/app/analytics?range=30d", "analytics");
await dark.setViewportSize({ width: 1440, height: 1200 });
await shot(dark, "/app/analytics?view=costs&range=7d", "costs");
// The strongest models against the local one, which is free and too small for some requests.
await shot(dark, "/app/routing?simulate=relay/quality&strategy=lowest_cost", "simulation", async (page) => {
  const team = JSON.parse(await page.evaluate(() => fetch("/api/auth/me").then((r) => r.text()))).teams[0].id;
  const id = await page.evaluate(async (path) => {
    const policies = await fetch(`${path}/routing/policies`).then((r) => r.json());
    const named = (alias) => policies.find((p) => p.alias === alias);
    const candidate = Object.fromEntries(Object.entries(named("relay/quality")).filter(([k]) => k !== "id" && k !== "updated_at"));
    const csrf = (await fetch("/api/auth/me").then((r) => r.json())).csrf_token;
    const made = await fetch(`${path}/simulations`, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ candidate: { ...candidate, rules: named("relay/local").rules }, days: 7 }) });
    if (!made.ok) throw new Error(await made.text());
    return (await made.json()).id;
  }, `/api/teams/${team}`);
  await page.goto(`/app/routing?view=simulations&id=${id}`);
  await page.getByRole("heading", { name: "Which requests move" }).waitFor();
  await page.waitForTimeout(700);
});
await shot(dark, "/app/settings", "semantic-cache", async (page) => {
  await page.getByRole("tab", { name: "Cache" }).click();
  await page.getByText("Matched while observing").waitFor();
});
await dark.setViewportSize({ width: 1440, height: 900 });
await shot(dark, "/app/playground", "playground", async (page) => {
  await page.getByLabel("Message", { exact: true }).fill("Why do circuit breakers need a half-open state?");
  await page.getByLabel("Message", { exact: true }).press("Enter");
  await page.getByTestId("response-meta").waitFor();
  await page.waitForTimeout(500);
});
// The picture is one of these screenshots, so nothing private can end up in it.
const picture = `${out}failover-lab.png`;
const withImage = async (page) => {
  await page.getByLabel("Endpoint", { exact: true }).selectOption("responses");
  await page.getByLabel("Model", { exact: true }).selectOption("openai-sim/sim-gpt-small");
  await page.getByLabel("Reasoning effort", { exact: true }).selectOption("low");
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles(picture);
  await page.getByAltText("failover-lab.png").waitFor();
  await page.getByLabel("Message", { exact: true }).fill("What does this diagram show?");
};
await shot(dark, "/app/playground", "playground-image", async (page) => {
  await withImage(page);
  await page.getByLabel("Message", { exact: true }).press("Enter");
  await page.getByTestId("response-meta").waitFor();
  await page.waitForTimeout(500);
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles(picture);
  await page.getByLabel("Message", { exact: true }).fill("And which provider answered?");
});
await shot(dark, "/app/playground", "compare", async (page) => {
  await page.getByRole("tab", { name: "Compare" }).click();
  await page.getByLabel("Shared prompt", { exact: true }).fill("Why do circuit breakers need a half-open state?");
  await page.getByRole("button", { name: /^Run \d requests/ }).click();
  await page.waitForTimeout(6000);
});
await shot(dark, "/app/providers", "providers");
await shot(dark, "/app/providers/new", "add-provider");
const light = await session("light");
await shot(light, "/app?range=7d", "overview-light");
await light.screenshot({ path: `${pub}dashboard-light.png` });
const phone = await session("dark", { width: 390, height: 844 });
await shot(phone, "/app?range=7d", "overview-mobile");
await shot(phone, "/app/playground", "playground-image-mobile", async (page) => {
  await withImage(page);
  await page.getByRole("tabpanel").getByTestId("image-input").scrollIntoViewIfNeeded();
});
const landing = await dark.context().newPage();
await shot(landing, "/", "landing", (page) => page.waitForTimeout(3000));
// Only when Grafana runs too; it is optional.
const grafana = process.env.GRAFANA_URL ?? "http://localhost:3001";
if (await fetch(grafana).then(() => true, () => false)) {
  await dark.setViewportSize({ width: 1440, height: 1160 });
  for (const [board, name] of [["relay-failover-breakers", "grafana"], ["relay-provider-comparison", "grafana-providers"]]) {
    await shot(dark, `${grafana}/d/${board}?kiosk&theme=dark&from=now-15m&to=now`, name, (page) => page.waitForTimeout(4000));
  }
} else console.log("Grafana does not answer: its pictures were left as they are");
await browser.close();
