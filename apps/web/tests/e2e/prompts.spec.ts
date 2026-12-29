import { expect, test } from "@playwright/test";

import { API, createKey, openDemo, unique } from "./helpers";

test.beforeEach(({ page }) => openDemo(page));

test("a prompt goes from a draft to a request, a new version and back", async ({ page }) => {
  const name = `e2e-${unique()}`;
  await page.goto("/app/prompts");
  await page.getByRole("button", { name: "New prompt" }).first().click();
  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();

  await page.getByRole("textbox", { name: "Message 1", exact: true }).fill("Answer in the voice of {{tone}}.");
  await page.getByLabel("Default of tone").fill("a pirate");
  await page.getByRole("textbox", { name: "question", exact: true }).fill("{{tone}}?");
  await page.getByRole("button", { name: "Show messages" }).click();
  await expect(page.getByRole("list", { name: "Rendered messages" })).toContainText("Answer in the voice of a pirate.");
  await expect(page.getByRole("list", { name: "Rendered messages" })).toContainText("{{tone}}?");
  await page.getByRole("button", { name: "Publish version 1" }).click();
  await expect(page.getByRole("button", { name: "Publish version 2" })).toBeVisible();

  await page.getByRole("tab", { name: "Labels" }).click();
  await page.getByRole("button", { name: "Set label" }).click();
  await expect(page.getByText("Version 1", { exact: false }).first()).toBeVisible();

  await page.getByRole("tab", { name: "Edit" }).click();
  await page.getByRole("textbox", { name: "Message 1", exact: true }).fill("Answer briefly, like {{tone}}.");
  await page.getByRole("button", { name: "Publish version 2" }).click();
  await expect(page.getByRole("button", { name: "Publish version 3" })).toBeVisible();
  await page.getByRole("tab", { name: "Versions" }).click();
  await expect(page.getByLabel("Differences")).toContainText("+ Answer briefly, like {{tone}}.");
  await page.getByRole("tab", { name: "Labels" }).click();
  await page.getByRole("button", { name: "Set label" }).click();
  await expect(page.getByRole("button", { name: "Back to version 1" })).toBeVisible();

  const key = await createKey(page, `e2e ${unique()}`);
  const ask = () => page.request.post(`${API}/v1/chat/completions`, {
    headers: { Authorization: `Bearer ${key}` },
    data: { model: "openai-sim/sim-gpt-small", max_tokens: 40, relay: { prompt: { name, variables: { question: "Why?" } } } },
  });
  expect((await ask()).headers()["x-relay-prompt"]).toBe(`${name}@2`);
  await page.goto("/app/prompts");
  await page.getByRole("row", { name: `Open ${name}` }).click();
  await page.getByRole("tab", { name: "Labels" }).click();
  await page.getByRole("button", { name: "Back to version 1" }).click();
  await expect(page.getByText("Rolled back")).toBeVisible();
  const answer = await ask();
  expect(answer.headers()["x-relay-prompt"]).toBe(`${name}@1`);
  await page.goto(`/app/requests?id=${answer.headers()["x-relay-request-id"]}`);
  await expect(page.getByRole("link", { name: `${name}, version 1 (production)` })).toBeVisible();
});

test("an experiment shows its cost first and its results afterwards", async ({ page }) => {
  const name = `e2e-${unique()}`;
  await page.goto("/app/prompts");
  await page.getByRole("button", { name: "New prompt" }).first().click();
  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create" }).click();
  await page.getByRole("button", { name: "Publish version 1" }).click();
  await expect(page.getByRole("button", { name: "Publish version 2" })).toBeVisible();

  await page.goto("/app/prompts?tab=experiments");
  await page.getByRole("button", { name: "New experiment" }).click();
  const form = page.getByRole("dialog");
  await form.getByLabel("Name").fill(name);
  await form.getByLabel("Prompt").selectOption({ label: name });
  await form.getByLabel("openai-sim/sim-gpt-small").check();
  await form.getByRole("textbox", { name: "Cases" }).fill('{"product": "Relay", "question": "One?"}\n{"product": "Relay", "question": "Two?"}');
  await form.getByLabel("Keep the answers").check();
  await form.getByRole("button", { name: "Estimate cost" }).click();
  await expect(page.getByText("0 of 2 calls")).toBeVisible();
  await page.getByRole("button", { name: "Start", exact: true }).click();
  await page.getByRole("button", { name: "Start experiment" }).click();
  await expect(page.getByText("2 of 2 calls")).toBeVisible({ timeout: 30_000 });
  await page.getByRole("group", { name: "Rating of answer 1" }).getByRole("button", { name: "4 of 5" }).click();
  await expect(page.getByText("4.0 (1)")).toBeVisible();
});
