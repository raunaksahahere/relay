import { expect, type Page, test } from "@playwright/test";

import { chat, createKey, openDemo, unique } from "./helpers";

// A simulated model server that speaks the OpenAI protocol (docker-compose.models.yml).
const SERVER = process.env.E2E_MODEL_SERVER ?? "http://model-server:9000/v1";
const KEY = "simulated-key";

// One deployment goes through its whole life, so the steps depend on each other.
test.describe.configure({ mode: "serial" });

const slug = `lab-${unique()}`;
const alias = `relay/e2e-${unique()}`;
const model = (page: Page, id: string) => page.getByTestId(`model-${id}`);
const tab = async (page: Page, name: string) => {
  await page.goto(`/app/providers/${slug}`);
  await page.getByRole("tab", { name }).click();
};

test.beforeEach(({ page }) => openDemo(page));

test("a provider is added, checked, and its models imported with a price", async ({ page }) => {
  await page.goto("/app/providers");
  await page.getByRole("link", { name: "Add provider" }).click();
  await page.getByLabel("Search providers").fill("compat");
  await page.getByTestId("preset-openai-compatible").click();
  await page.getByLabel("Display name").fill(slug);
  await expect(page.getByLabel("Deployment ID")).toHaveValue(slug);
  await page.getByLabel("Base URL").fill(SERVER);
  await page.getByLabel("API key").fill("not-the-right-key");
  await page.getByRole("button", { name: "Check connection" }).click();
  // The check says which step failed, and nothing was saved.
  await expect(page.getByRole("list", { name: "Connection check" })).toContainText("Credentials accepted: failed");
  await page.getByRole("button", { name: "Back" }).click();
  await page.getByLabel("API key").fill(KEY);
  await page.getByRole("button", { name: "Check connection" }).click();
  await expect(page.getByText("6 models")).toBeVisible();
  await page.getByRole("button", { name: "Continue", exact: true }).click();

  await page.getByLabel("Search models").fill("demo-chat");
  await page.getByLabel("Select demo-chat").check();
  const offer = page.getByTestId("offer-demo-chat");
  await expect(offer).toContainText("No price is known");
  await offer.getByRole("button", { name: "Configure" }).click();
  await offer.getByLabel("Price").selectOption("custom");
  await offer.getByLabel("Input", { exact: false }).first().fill("2");
  await offer.getByLabel("Output", { exact: false }).first().fill("4");
  await page.getByRole("button", { name: "Review" }).click();
  await expect(page.getByText(`${slug}/demo-chat`)).toBeVisible();
  await expect(page.locator("body")).not.toContainText(KEY);
  await page.getByRole("button", { name: "Save provider" }).click();

  const done = page.getByTestId("setup-done");
  await expect(done).toContainText("No routing policy has changed");
  await done.getByRole("button", { name: "Send test request" }).click();
  await expect(page.getByTestId("test-answer")).toContainText("[simulated demo-chat]");
});

test("models are discovered and imported, then described and priced", async ({ page }) => {
  await tab(page, "Models");
  await expect(page.getByText(/^6 models, refreshed/)).toBeVisible();
  // Setup has just fetched the list, and Relay asks a provider at most every ten seconds.
  await expect(async () => {
    await page.getByRole("button", { name: "Refresh models" }).click();
    await expect(page.getByText("Models refreshed")).toBeVisible({ timeout: 1500 });
  }).toPass({ intervals: [2000], timeout: 20_000 });
  for (const id of ["demo-slow", "demo-broken", "demo-large"]) {
    await page.getByLabel(`Select ${id}`).check();
    const offer = page.getByTestId(`offer-${id}`);
    if (!(await offer.getByLabel("Price").isVisible())) await offer.getByRole("button", { name: "Configure" }).click();
    await offer.getByLabel("Price").selectOption("free");
  }
  await page.getByRole("button", { name: "Import 3 models" }).click();
  await expect(model(page, "demo-large")).toContainText("Free");

  await page.getByRole("button", { name: "Edit demo-large" }).click();
  await page.getByRole("dialog").getByLabel("Tool calling", { exact: true }).check();
  await page.getByRole("button", { name: "Save model" }).click();
  await expect(model(page, "demo-large")).toContainText("Tools");

  await page.getByRole("button", { name: "Price of demo-large" }).click();
  await page.getByRole("dialog").getByLabel("Price").selectOption("maximum");
  await page.getByRole("dialog").getByLabel("Input", { exact: false }).first().fill("3");
  await page.getByRole("dialog").getByLabel("Output", { exact: false }).first().fill("9");
  await page.getByRole("button", { name: "Save price" }).click();
  await expect(model(page, "demo-large")).toContainText("$3.00 in, $9.00 out");
});

test("a policy falls back between deployments, and the log explains it", async ({ page }) => {
  await page.goto("/app/routing");
  await page.getByRole("button", { name: "New policy" }).click();
  await page.getByLabel("Alias").fill(alias);
  const add = page.getByLabel("Add a model");
  await add.selectOption({ label: `${slug}/demo-broken` });
  await add.selectOption({ label: `${slug}/demo-chat` });
  await add.selectOption({ label: "openai-sim/sim-gpt-small" });
  await expect(page.getByTestId("preview")).toContainText(`ranked ${slug}/demo-broken first`);
  await page.getByLabel("Uses tools").check();
  await expect(page.getByTestId("preview")).toContainText("The request needs tools");
  await expect(page.getByTestId("preview")).toContainText("ranked openai-sim/sim-gpt-small first");
  await page.getByRole("button", { name: "Save policy" }).click();
  await expect(page.getByRole("button", { name: new RegExp(alias) })).toBeVisible();

  await page.goto("/app/playground");
  await page.getByLabel("Model", { exact: true }).selectOption(alias);
  await page.getByLabel("Message", { exact: true }).fill("Hello through a policy");
  await page.getByLabel("Message", { exact: true }).press("Enter");
  const meta = page.getByTestId("response-meta");
  await expect(meta).toContainText("demo-chat");
  await meta.getByRole("link", { name: "Inspect routing and trace" }).click();
  const detail = page.getByRole("dialog");
  await expect(detail.getByText(`${slug}/demo-broken`).first()).toBeVisible();
  await expect(detail.getByText(`${slug}/demo-chat`).first()).toBeVisible();
});

test("models are compared side by side, and one is cancelled alone", async ({ page }) => {
  await page.goto("/app/playground");
  await page.getByRole("tab", { name: "Compare" }).click();
  await page.getByRole("button", { name: "Add a model" }).click();
  await page.getByLabel("Model 1", { exact: true }).selectOption(`${slug}/demo-chat`);
  await page.getByLabel("Model 2", { exact: true }).selectOption(`${slug}/demo-broken`);
  await page.getByLabel("Model 3", { exact: true }).selectOption(`${slug}/demo-slow`);
  await expect(page.getByTestId("compare-estimate")).toContainText("At most about");
  await page.getByLabel("Shared prompt").fill("One prompt for every model, with enough words that the slow answer takes some seconds to arrive");
  await page.getByRole("button", { name: "Run 3 requests" }).click();

  const slow = page.getByTestId("compare-3");
  await expect(slow.getByTestId("compare-answer")).toContainText("[simulated");
  await page.getByRole("button", { name: `Cancel ${slug}/demo-slow` }).click();
  await expect(slow).toContainText("Cancelled");
  // One failure and one cancellation leave the others alone.
  const first = page.getByTestId("compare-1");
  await expect(first).toContainText("Finished");
  await expect(first).toContainText(`${slug}/demo-chat`);
  await expect(first).toContainText("Stop");
  await expect(page.getByTestId("compare-2")).toContainText("Failed");
  await expect(page.getByTestId("compare-2").getByRole("alert")).toBeVisible();
  await expect(first.getByRole("link", { name: "Inspect the request" })).toBeVisible();
});

test("a credential is replaced and never shown", async ({ page }) => {
  await tab(page, "Configuration");
  const replace = async (key: string) => {
    await page.getByRole("button", { name: "Replace key" }).click();
    await expect(page.getByLabel("Provider API key")).toHaveValue("");
    await page.getByLabel("Provider API key").fill(key);
    await page.getByRole("button", { name: "Save key" }).click();
    await expect(page.getByRole("dialog")).toBeHidden();
  };
  await replace("a-revoked-key-0000");
  await expect(page.getByText("0000", { exact: false }).first()).toBeVisible();
  await page.getByRole("tab", { name: "Diagnostics" }).click();
  await page.getByRole("button", { name: "Test connection" }).click();
  await expect(page.getByRole("list", { name: "Connection check" })).toContainText("Credentials accepted: failed");
  await page.getByRole("tab", { name: "Configuration" }).click();
  await replace(KEY);
  await page.getByRole("tab", { name: "Diagnostics" }).click();
  await page.getByRole("button", { name: "Test connection" }).click();
  await expect(page.getByRole("list", { name: "Connection check" })).toContainText("Models listed: passed");
  await page.getByRole("tab", { name: "Activity" }).click();
  await expect(page.getByText(/credential/i).first()).toBeVisible();
});

test("a disabled deployment gets no traffic, and a deleted one is gone", async ({ page }) => {
  const key = await createKey(page, `e2e ${unique()}`);
  await tab(page, "Overview");
  await page.getByRole("switch", { name: `Enable ${slug}` }).click();
  await expect(page.getByRole("switch", { name: `Enable ${slug}` })).not.toBeChecked();
  expect((await chat(page, key, alias)).headers()["x-relay-provider"]).toBe("openai-sim");
  expect((await chat(page, key, `${slug}/demo-chat`)).ok()).toBe(false);

  await page.goto("/app/routing");
  await page.getByRole("button", { name: new RegExp(alias) }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("button", { name: "Delete policy" }).click();
  await expect(page.getByText("Policy deleted")).toBeVisible();
  await tab(page, "Configuration");
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("button", { name: "Delete deployment" }).click();
  await expect(page).toHaveURL(/\/app\/providers$/);
  await expect(page.getByTestId("provider-openai-sim")).toBeVisible();
  await expect(page.getByTestId(`provider-${slug}`)).toHaveCount(0);
});
