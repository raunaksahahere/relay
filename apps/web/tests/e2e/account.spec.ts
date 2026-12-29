import { expect, test } from "@playwright/test";

import { API, chat, openDemo, unique } from "./helpers";

const PASSWORD = "correct-horse-battery";

test("a new person signs up, gets a key, signs out and back in", async ({ page }) => {
  const email = `e2e-${unique()}@example.com`;
  await page.goto("/signup");
  await page.getByLabel("Your name").fill("Robin Example");
  await page.getByLabel("Team name").fill("E2E Team");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill("short");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByText("Use at least 10 characters")).toBeVisible();
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create account" }).click();

  // The guide explains what is missing, keeps the choice over a reload, and sees the request.
  await expect(page.getByRole("heading", { name: "Get started" })).toBeVisible();
  await page.getByRole("radio", { name: /Your provider account/ }).click();
  await expect(page.getByRole("link", { name: "Set up OpenAI" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Create key" })).toBeDisabled();
  await page.reload();
  await expect(page.getByRole("radio", { name: /Your provider account/ })).toBeChecked();
  await page.getByRole("radio", { name: /Simulated models/ }).click();
  await page.getByRole("button", { name: "Create key" }).click();
  await expect(page.getByTestId("new-key")).toHaveText(/^relay_sk_/);
  const key = await page.getByTestId("new-key").innerText();
  const model = await page.getByLabel("Model").inputValue();
  await expect(page.getByText("Waiting for a request")).toBeVisible();
  expect((await chat(page, key, model)).status()).toBe(200);
  await page.getByRole("link", { name: "Inspect routing, cost and trace" }).click();
  await expect(page).toHaveURL(/\/app\/requests\?id=/);
  await page.goto("/app");

  await page.getByRole("button", { name: "Account menu" }).click();
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/signin/);
  await page.goto("/app/keys");
  await expect(page).toHaveURL(/signin\?next=/);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill("wrong-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.locator("form").getByRole("alert")).toBeVisible();
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page).toHaveURL(/\/app\/keys/);
  await expect(page.getByText("First application")).toBeVisible();
});

test("an invited person joins with the role they were given", async ({ page, browser }) => {
  await page.goto("/signup");
  await page.getByLabel("Your name").fill("Owner Example");
  await page.getByLabel("Team name").fill("Invite Team");
  await page.getByLabel("Email").fill(`e2e-${unique()}@example.com`);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("button", { name: /Team: Invite Team/ })).toBeVisible();
  await page.goto("/app/team");
  await page.getByRole("button", { name: "Invite", exact: true }).click();
  await page.getByLabel("Email").fill(`e2e-${unique()}@example.com`);
  await page.getByLabel("Role", { exact: true }).selectOption("VIEWER");
  await page.getByRole("button", { name: "Create invitation" }).click();
  const url = new URL(await page.getByTestId("invite-url").innerText());

  const guest = await (await browser.newContext()).newPage();
  await guest.goto(url.pathname + url.hash);
  await guest.getByLabel("Your name").fill("Guest Example");
  await guest.getByLabel("Password").fill(PASSWORD);
  await guest.getByRole("button", { name: "Create account and join" }).click();
  await expect(guest.getByRole("button", { name: /Team: Invite Team/ })).toContainText("Viewer");
  await guest.goto("/app/keys");
  await expect(guest.getByRole("heading", { name: "API keys" })).toBeVisible();
  await expect(guest.getByRole("button", { name: "Create key" })).toHaveCount(0);
});

test("a terminal is signed in through the browser, once", async ({ page }) => {
  await openDemo(page);
  const start = async () => (await page.request.post(`${API}/api/client/login`, { data: { client: "E2E terminal" } })).json();
  const collect = (login: { device_code: string }) => page.request.post(`${API}/api/client/login/token`, { data: { device_code: login.device_code } });
  const login = await start();
  expect((await collect(login)).status()).toBe(400);
  await page.goto("/app/cli");
  await page.getByLabel("Code").fill(login.user_code.replace("-", "").toLowerCase());
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByText("E2E terminal")).toBeVisible();
  await expect(page.getByTestId("login-code")).toHaveText(login.user_code);
  await page.getByLabel("Create embeddings").uncheck();
  await page.getByLabel("Daily limit in USD").fill("0.5");
  await page.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByText("Return to your terminal")).toBeVisible();
  const { key, scopes } = await (await collect(login)).json();
  expect(scopes).toEqual(["chat", "keys", "models", "read"]);
  expect((await collect(login)).status()).toBe(400);
  const headers = { Authorization: `Bearer ${key}` };
  expect((await (await page.request.get(`${API}/api/client/me`, { headers })).json()).budgets[0].limit_micro).toBe(500_000);
  expect((await page.request.delete(`${API}/api/client/me`, { headers })).status()).toBe(204);
  expect((await page.request.get(`${API}/api/client/me`, { headers })).status()).toBe(401);

  const other = await start();
  await page.goto(`/app/cli?code=${other.user_code}`);
  await page.getByRole("button", { name: "Decline" }).click();
  await expect(page.getByText("The terminal gets no access")).toBeVisible();
  expect((await collect(other)).status()).toBe(403);
});
