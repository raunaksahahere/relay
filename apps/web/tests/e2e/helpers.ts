import { expect, type Page } from "@playwright/test";

export const API = process.env.E2E_API_URL ?? "http://localhost:8000";
export const unique = () => `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;

export async function openDemo(page: Page) {
  await page.goto("/signin");
  await page.getByRole("button", { name: "Open the demo account" }).click();
  await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
}

/** A team of its own, for tests whose settings would get in the way of others. */
export async function openNewTeam(page: Page) {
  await page.goto("/signup");
  await page.getByLabel("Your name").fill("Robin Example");
  await page.getByLabel("Team name").fill("E2E Team");
  await page.getByLabel("Email").fill(`e2e-${unique()}@example.com`);
  await page.getByLabel("Password").fill("correct-horse-battery");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Get started" })).toBeVisible();
}

/** Creates an API key through the interface and returns the secret, which is shown once. */
export async function createKey(page: Page, name: string): Promise<string> {
  await page.goto("/app/keys");
  await page.getByRole("button", { name: "Create key" }).first().click();
  await page.getByLabel("Name").fill(name);
  await page.getByRole("dialog").getByRole("button", { name: "Create key" }).click();
  const key = await page.getByTestId("new-key").innerText();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByTestId("new-key")).toBeHidden();
  return key;
}

export const chat = (page: Page, key: string, model = "relay/auto", extra: object = {}) =>
  page.request.post(`${API}/v1/chat/completions`, {
    headers: { Authorization: `Bearer ${key}` },
    data: { model, max_tokens: 50, messages: [{ role: "user", content: "E2E request" }], relay: { cache: "bypass" }, ...extra },
  });
