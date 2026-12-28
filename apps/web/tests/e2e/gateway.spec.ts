import { expect, test } from "@playwright/test";
import OpenAI from "openai";

import { API, chat, createKey, openDemo, unique } from "./helpers";

test.beforeEach(({ page }) => openDemo(page));

test("a key works, shows up in the logs, and stops working once revoked", async ({ page }) => {
  const name = `e2e ${unique()}`;
  const key = await createKey(page, name);
  const response = await chat(page, key);
  expect(response.status()).toBe(200);
  const id = response.headers()["x-relay-request-id"]!;

  await page.goto(`/app/requests?search=${id}`);
  const row = page.getByRole("row", { name: /Open request to relay\/auto/ });
  await expect(row).toHaveCount(1);
  await expect(row).toContainText(name);
  await row.click();
  await page.getByRole("tab", { name: "Routing" }).click();
  await expect(page.getByText(/with strategy balanced ranked/)).toBeVisible();
  await page.getByRole("tab", { name: "Timeline" }).click();
  await expect(page.getByText("Rate limit accepted")).toBeVisible();
  await page.getByRole("tab", { name: "Cost" }).click();
  await expect(page.getByText("Reserved before the call")).toBeVisible();

  await page.goto("/app/keys");
  await page.getByRole("button", { name: `Revoke ${name}` }).click();
  await page.getByRole("button", { name: "Revoke key" }).click();
  await expect(page.getByText("Key revoked")).toBeVisible();
  await expect(page.getByRole("row", { name: new RegExp(name) })).toContainText("Revoked");
  expect((await chat(page, key)).status()).toBe(401);
});

test("the official OpenAI JavaScript SDK works unchanged", async ({ page }) => {
  const client = new OpenAI({ apiKey: await createKey(page, `e2e ${unique()}`), baseURL: `${API}/v1`, maxRetries: 0 });
  const model = "openai-sim/sim-gpt-small";
  const ask = [{ role: "user" as const, content: "Hello from the SDK" }];
  const tools = [{ type: "function" as const, function: { name: "get_weather", parameters: { type: "object", properties: { city: { type: "string" } }, required: ["city"] } } }];

  const { data, response } = await client.chat.completions.create({ model, messages: ask, max_tokens: 40 }).withResponse();
  expect(data.choices[0]!.message.content).toContain("Simulated");
  expect(data.usage!.total_tokens).toBeGreaterThan(0);
  expect(response.headers.get("x-relay-provider")).toBe("openai-sim");

  const stream = client.chat.completions.stream({ model, messages: ask, max_tokens: 40 });
  let seen = "";
  for await (const chunk of stream) seen += chunk.choices[0]?.delta.content ?? "";
  expect((await stream.finalChatCompletion()).choices[0]!.message.content).toBe(seen);

  // The SDK puts streamed tool calls together from their pieces.
  const called = await client.chat.completions.stream({ model, messages: ask, tools, tool_choice: "required" }).finalChatCompletion();
  const call = called.choices[0]!.message.tool_calls![0]!;
  if (call.type !== "function") throw new Error("not a function call");
  expect(call.function.name).toBe("get_weather");
  expect(JSON.parse(call.function.arguments)).toHaveProperty("city");

  await expect(client.chat.completions.create({ model: "nope/none", messages: ask })).rejects.toMatchObject({ status: 404 });
  expect((await client.models.list()).data.map((m) => m.id)).toContain("relay/auto");
});

test("the playground runs a tool call round trip", async ({ page }) => {
  await page.goto("/app/playground");
  await page.getByLabel("Model", { exact: true }).selectOption("openai-sim/sim-gpt-small");
  await page.getByText("Tools and output format").click();
  await page.getByRole("button", { name: "Use an example tool" }).click();
  await page.getByLabel("Message", { exact: true }).fill("Call get_weather for Pune");
  await page.getByLabel("Message", { exact: true }).press("Enter");
  await expect(page.getByRole("list", { name: "Tool calls" })).toContainText("get_weather");
  await page.getByLabel("Result of get_weather").fill("31 degrees");
  await page.getByRole("button", { name: "Send results" }).click();
  await expect(page.getByTestId("answer").last()).toContainText('The tool returned: "31 degrees"');
});

test("the playground streams an answer and reports what it cost", async ({ page }) => {
  await page.goto("/app/playground");
  await page.getByLabel("Model", { exact: true }).selectOption("openai-sim/sim-gpt-small");
  await page.getByLabel("Message", { exact: true }).fill("Hello from Playwright");
  await expect(page.getByText("Hello from Playwright").first()).toBeVisible();
  await page.getByLabel("Message", { exact: true }).press("Enter");
  const meta = page.getByTestId("response-meta");
  await expect(meta).toContainText("openai-sim");
  await expect(meta).toContainText("First token");
  await expect(page.getByTestId("answer")).not.toBeEmpty();
  await page.getByRole("tab", { name: "Raw" }).click();
  await expect(page.getByText(/stream events/)).toBeVisible();
  await meta.getByRole("link", { name: "Inspect routing and trace" }).click();
  await expect(page.getByRole("dialog").getByText("openai-sim/sim-gpt-small").first()).toBeVisible();
});

test("a budget that is too small refuses the request before any provider is called", async ({ page }) => {
  const name = `e2e budget ${unique()}`;
  const keyName = `e2e ${unique()}`;
  const key = await createKey(page, keyName);
  await page.goto("/app/budgets?create=1");
  await page.getByLabel("Name").fill(name);
  await page.getByLabel("Limit (USD)").fill("0.000001");
  await page.getByLabel("Applies to").selectOption({ label: `Key: ${keyName}` });
  await page.getByRole("button", { name: "Save budget" }).click();
  await expect(page.getByRole("heading", { name: new RegExp(name) })).toBeVisible();

  const refused = await chat(page, key, "openai-sim/sim-gpt-large");
  expect(refused.status()).toBe(402);
  expect((await refused.json()).error.code).toBe("budget_exceeded");
  await page.reload();
  await expect(page.getByText("Budget exceeded").first()).toBeVisible();

  await page.getByRole("button", { name: `Delete ${name}` }).click();
  await page.getByRole("button", { name: "Delete budget" }).click();
  await expect(page.getByText("Budget deleted")).toBeVisible();
  await expect(page.getByRole("heading", { name: new RegExp(name) })).toHaveCount(0);
  expect((await chat(page, key, "openai-sim/sim-gpt-large")).status()).toBe(200);
});

test("a rate limit on one key is enforced and shown", async ({ page }) => {
  const name = `e2e ${unique()}`;
  const key = await createKey(page, name);
  await page.goto("/app/limits");
  await page.getByRole("button", { name: "Add limit" }).click();
  await page.getByLabel("Applies to").selectOption({ label: `Key: ${name}` });
  await page.getByLabel("Requests per minute").fill("2");
  await page.getByRole("button", { name: "Save limit" }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();
  const codes = [];
  for (let i = 0; i < 4; i++) codes.push((await chat(page, key)).status());
  expect(codes).toEqual([200, 200, 429, 429]);
  await page.getByRole("button", { name: `Remove limit for ${name}` }).click();
  await page.getByRole("button", { name: "Remove limit", exact: true }).click();
  await expect(page.getByText("Rate limit removed")).toBeVisible();
  await expect(page.getByRole("heading", { name })).toHaveCount(0);
});

test("a routing policy can be created, reordered by keyboard, used and deleted", async ({ page }) => {
  const alias = `relay/e2e-${unique()}`;
  const key = await createKey(page, `e2e ${unique()}`);
  await page.goto("/app/routing");
  await page.getByRole("button", { name: "New policy" }).click();
  await page.getByLabel("Alias").fill(alias);
  const add = page.getByLabel("Add a model");
  await add.selectOption({ label: "anthropic-sim/sim-claude-small" });
  await add.selectOption({ label: "openai-sim/sim-gpt-small" });
  await expect(page.getByTestId("preview")).toContainText("ranked anthropic-sim/sim-claude-small first");
  const handle = page.getByRole("button", { name: "Move openai-sim/sim-gpt-small" });
  await handle.focus();
  await page.keyboard.press("Space");
  await page.waitForTimeout(150);
  await page.keyboard.press("ArrowUp");
  await page.waitForTimeout(150);
  await page.keyboard.press("Space");
  await expect(page.getByTestId("preview")).toContainText("ranked openai-sim/sim-gpt-small first");
  await page.getByRole("button", { name: "Save policy" }).click();
  await expect(page.getByRole("button", { name: new RegExp(alias) })).toBeVisible();
  expect((await chat(page, key, alias)).headers()["x-relay-provider"]).toBe("openai-sim");
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("button", { name: "Delete policy" }).click();
  // An open dialog hides the page from role queries, so wait for the outcome itself.
  await expect(page.getByText("Policy deleted")).toBeVisible();
  await expect(page.getByRole("button", { name: new RegExp(alias) })).toHaveCount(0);
  expect((await chat(page, key, alias)).status()).toBe(404);
});
