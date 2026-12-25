import { expect, test } from "@playwright/test";

import { unique } from "./helpers";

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

  await expect(page.getByText("Team: E2E Team")).toBeVisible();
  await page.getByRole("button", { name: "Create key" }).click();
  await expect(page.getByTestId("new-key")).toHaveText(/^relay_sk_/);
  await page.getByRole("button", { name: "I have saved it" }).click();
  await page.getByRole("link", { name: "Open dashboard" }).click();
  await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
  await expect(page.getByText("No requests yet")).toBeVisible();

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
  await expect(page.getByText("First key")).toBeVisible();
});

test("an invited person joins with the role they were given", async ({ page, browser }) => {
  await page.goto("/signup");
  await page.getByLabel("Your name").fill("Owner Example");
  await page.getByLabel("Team name").fill("Invite Team");
  await page.getByLabel("Email").fill(`e2e-${unique()}@example.com`);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByText("Team: Invite Team")).toBeVisible();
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
