import { type BrowserContext, expect, test } from "@playwright/test";

import { API, chat, createKey, openNewTeam, unique } from "./helpers";

// One new team for all of them: an address may create only a few accounts in a short time.
let session: Awaited<ReturnType<BrowserContext["cookies"]>>;
test.beforeAll(async ({ browser }) => {
  const page = await browser.newPage();
  await openNewTeam(page);
  session = await page.context().cookies();
  await page.close();
});
test.beforeEach(({ context }) => context.addCookies(session));

const mail = { messages: [{ role: "user", content: "Write to ann@example.com now" }] };

test("a guardrail is tried, previewed, enforced and seen in the log", async ({ page }) => {
  const key = await createKey(page, `e2e ${unique()}`);
  await page.goto("/app/guardrails");
  await page.getByRole("button", { name: "Create rule" }).first().click();
  await page.getByLabel("Name").fill("No addresses");
  await page.getByLabel("Try it").fill("Card 4111 1111 1111 1111 of ann@example.com");
  await page.getByRole("button", { name: "Check sample" }).click();
  await expect(page.getByText("Card [CARD] of [EMAIL]")).toBeVisible();
  await page.getByRole("button", { name: "Save rule" }).click();
  await expect(page.getByRole("heading", { name: /No addresses/ })).toBeVisible();

  const model = "openai-sim/sim-gpt-small";
  expect(await (await chat(page, key, model, mail)).text()).toContain("ann@example.com");
  await page.reload();
  await expect(page.getByText("would redact in 1 request")).toBeVisible();

  await page.getByRole("button", { name: "Edit No addresses" }).click();
  await page.getByLabel("Mode").selectOption("enforce");
  await expect(page.getByText("Streamed answers will arrive in one piece")).toBeVisible();
  await page.getByRole("button", { name: "Save rule" }).click();
  await expect(page.getByText("Enforced", { exact: true })).toBeVisible();
  const redacted = await chat(page, key, model, mail);
  const text = await redacted.text();
  expect(text).toContain("[EMAIL]");
  expect(text).not.toContain("ann@example.com");
  await page.goto(`/app/requests?id=${redacted.headers()["x-relay-request-id"]}`);
  await expect(page.getByRole("dialog").getByText("No addresses: redacted (request)")).toBeVisible();
});

test("conditions and a policy file: change, preview, apply and go back", async ({ page }) => {
  await page.goto("/app/routing");
  await page.goto("/app/policy");
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export" }).click();
  const file = await (await download).createReadStream().then(async (s) => { let t = ""; for await (const c of s) t += c; return JSON.parse(t); });
  expect(file.relay).toBe("relay.policy/v1");
  file.limits = { rpm: 77 };
  const auto = file.aliases.find((a: { alias: string }) => a.alias === "relay/auto");
  auto.rules[0].conditions = { max_input_tokens: 9000 };

  const box = page.getByLabel("Policy as JSON");
  await box.fill("{");
  await page.getByRole("button", { name: "Preview changes" }).click();
  await expect(page.getByText("This is not valid JSON.")).toBeVisible();
  await box.fill(JSON.stringify({ ...file, aliases: [{ ...auto, rules: [{ model: "nowhere/model" }] }] }));
  await page.getByRole("button", { name: "Preview changes" }).click();
  await expect(page.getByText(/nowhere\/model is not configured here/)).toBeVisible();
  await expect(page.getByRole("button", { name: /^Apply/ })).toHaveCount(0);
  await box.fill(JSON.stringify(file));
  await page.getByRole("button", { name: "Preview changes" }).click();
  await page.getByLabel("Note").fill("Tighter");
  await page.getByRole("button", { name: "Apply 2 changes" }).click();
  await expect(page.getByText("Policy applied")).toBeVisible();
  await expect(page.getByText("Tighter")).toBeVisible();
  await page.goto("/app/routing");
  await expect(page.getByText(/up to 9,000 input tokens/).first()).toBeVisible();

  await page.goto("/app/policy");
  await page.getByRole("button", { name: "Restore revision 1" }).click();
  await expect(page.getByText("Loosens a control")).toBeVisible();
  await page.getByRole("button", { name: "Apply 2 changes" }).click();
  await expect(page.getByText("Back to revision 1")).toBeVisible();
  await page.goto("/app/limits");
  await expect(page.getByText("77")).toHaveCount(0);
});

test("a tool is granted, called within its quota and revoked", async ({ page }) => {
  await page.goto("/app/keys");
  await page.getByRole("button", { name: "Create key" }).first().click();
  await page.getByLabel("Name").fill("tools");
  await page.getByLabel("Call the tools granted to the team").check();
  await page.getByRole("dialog").getByRole("button", { name: "Create key" }).click();
  const key = await page.getByTestId("new-key").innerText();
  const read = () => page.request.post(`${API}/api/client/documents`, { headers: { Authorization: `Bearer ${key}`, "Content-Type": "text/plain" }, data: "Hello" });
  expect((await read()).status()).toBe(403);

  await page.goto("/app/tools");
  await page.getByRole("button", { name: "Show tools" }).click();
  await page.getByRole("button", { name: "Grant extract_text" }).click();
  await page.getByLabel("Calls per day").fill("1");
  await page.getByRole("button", { name: "Grant tool" }).click();
  await expect(page.getByText("0 of 1 today")).toBeVisible();
  expect((await (await read()).json()).pages[0].text).toBe("Hello");
  expect((await read()).status()).toBe(429);
  await page.reload();
  await expect(page.getByText("1 of 1 today")).toBeVisible();
  await page.getByRole("button", { name: "Revoke extract_text" }).click();
  await page.getByRole("button", { name: "Revoke tool" }).click();
  await expect(page.getByText("Tool revoked")).toBeVisible();
  expect((await read()).status()).toBe(403);
});

test("a project gets a budget and a key of its own", async ({ page }) => {
  const free = await createKey(page, "free");
  await page.goto("/app/keys");
  await page.getByRole("button", { name: "Create key" }).first().click();
  await page.getByLabel("Name").fill("web");
  await page.getByText("Tie to a project or an end user").click();
  await page.getByLabel("Project").fill("web");
  await page.getByRole("dialog").getByRole("button", { name: "Create key" }).click();
  const own = await page.getByTestId("new-key").innerText();
  await page.goto("/app/budgets?create=1");
  await page.getByLabel("Name").fill("Web");
  await page.getByLabel("Limit (USD)").fill("1");
  await page.getByLabel("Applies to").selectOption("project");
  await page.getByLabel("Project", { exact: true }).fill("web");
  await expect(page.getByText(/1 active key is\./)).toBeVisible();
  await page.getByRole("button", { name: "Save budget" }).click();
  await expect(page.getByText("Project: web")).toBeVisible();
  const ask = (key: string) => page.request.post(`${API}/v1/chat/completions`, { headers: { Authorization: `Bearer ${key}`, "X-Relay-Project": "web" }, data: { model: "openai-sim/sim-gpt-large", max_tokens: 50, messages: [{ role: "user", content: "Hi" }] } });
  expect((await ask(free)).status()).toBe(403);
  expect((await ask(own)).status()).toBe(200);
  await page.reload();
  await expect(page.getByText("$0.00 of $1.00")).toHaveCount(0);
});
