import { expect, test } from "@playwright/test";

import { API, createKey, openDemo, unique } from "./helpers";

test.beforeEach(({ page }) => openDemo(page));

test("a session can be followed from a request to its course and back", async ({ page }) => {
  const key = await createKey(page, `e2e ${unique()}`);
  const session = `e2e-${unique()}`;
  let id = "";
  for (const model of ["openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"]) {
    const response = await page.request.post(`${API}/v1/chat/completions`, {
      headers: { Authorization: `Bearer ${key}`, "X-Relay-Session-Id": session, "X-Relay-Project": "e2e", "X-Relay-End-User": "someone@example.com" },
      data: { model, max_tokens: 50, messages: [{ role: "user", content: "E2E request" }] },
    });
    expect(response.status()).toBe(200);
    id = response.headers()["x-relay-request-id"]!;
  }
  await page.goto(`/app/requests?id=${id}`);
  await page.getByRole("link", { name: session }).click();
  const steps = page.getByRole("list", { name: "Requests of this session" }).getByRole("listitem");
  await expect(steps).toHaveCount(2);
  await expect(steps.nth(1)).toContainText("Model changed");
  await expect(page.getByText("someone@example.com")).toHaveCount(0);
  await steps.nth(1).getByRole("link", { name: "Inspect" }).click();
  await expect(page).toHaveURL(new RegExp(`requests\\?id=${id}`));

  await page.goto("/app/sessions?tab=projects");
  await page.getByRole("row", { name: /Open e2e,/ }).click();
  await expect(page.getByText("Project: e2e")).toBeVisible();
});

test("a playground conversation is one session", async ({ page }) => {
  await page.goto("/app/playground");
  for (const text of ["First", "Second"]) {
    await page.getByLabel("Message", { exact: true }).fill(text);
    await page.getByLabel("Message", { exact: true }).press("Enter");
    await expect(page.getByRole("link", { name: "Inspect routing and trace" })).toBeVisible();
  }
  await page.getByRole("link", { name: "Inspect routing and trace" }).click();
  await page.getByRole("link", { name: /^playground-/ }).click();
  await expect(page.getByRole("list", { name: "Requests of this session" }).getByRole("listitem")).toHaveCount(2);
});
