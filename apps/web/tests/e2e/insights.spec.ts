import { expect, test, type Page } from "@playwright/test";

import { API, createKey, openDemo, openNewTeam, unique } from "./helpers";

const ask = (page: Page, key: string, content: string) =>
  page.request.post(`${API}/v1/chat/completions`, {
    headers: { Authorization: `Bearer ${key}` },
    data: { model: "relay/auto", temperature: 0, max_tokens: 300, messages: [{ role: "user", content }], relay: { semantic_cache: true } },
  });

test("from a cost spike to a simulation of a cheaper policy and its draft", async ({ page }) => {
  await openDemo(page);
  await page.goto("/app/analytics?view=costs&range=7d");
  await expect(page.getByRole("heading", { name: "Unusual days" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Why it changed" })).toBeVisible();
  await page.getByRole("combobox", { name: "Group by" }).selectOption({ label: "Model" });
  await page.getByRole("link", { name: "Simulate" }).first().click();
  await expect(page.getByRole("heading", { name: "New simulation" })).toBeVisible();
  // Other tests change policies of the same demo team, and a change ends a simulation. The page says to start again.
  const form = page.url();
  const report = page.getByRole("heading", { name: "Which requests move" });
  const changed = page.getByText("The configuration changed while it ran");
  for (let run = 0; run < 3 && !(await report.isVisible()); run++) {
    if (run) await page.goto(form);
    await page.getByRole("button", { name: "Start simulation" }).click();
    await expect(report.or(changed)).toBeVisible({ timeout: 15_000 });
  }
  await expect(report).toBeVisible();
  await expect(page.getByRole("heading", { name: "How far to trust this" })).toBeVisible();
  await page.getByRole("button", { name: "Open as draft" }).click();
  await expect(page.getByRole("button", { name: "Simulate" })).toBeVisible();
});

test("a paraphrase is answered from the cache, a near match is not, and the log says why", async ({ page }) => {
  await openNewTeam(page);
  const key = await createKey(page, `semantic ${unique()}`);
  await page.goto("/app/settings");
  await page.getByRole("tab", { name: "Cache" }).click();
  await page.getByRole("button", { name: "Allow for an alias" }).click();
  await page.getByLabel("Requests sent to").selectOption("relay/auto");
  await page.getByLabel("Model that embeds questions").selectOption({ label: "openai-sim/sim-embed-words" });
  await page.getByRole("button", { name: "Start observing" }).click();
  const cache = page.getByRole("region", { name: "relay/auto" });
  await cache.getByRole("button", { name: "Serve answers" }).click();
  const dialog = page.getByRole("alertdialog").or(page.getByRole("dialog"));
  await expect(dialog).toContainText("Some of these answers can be wrong");
  await dialog.getByRole("button", { name: "Serve answers" }).click();
  // An open dialog hides the button behind it from this query, so first wait until it has closed.
  await expect(dialog).toHaveCount(0);
  await expect(cache.getByRole("button", { name: "Serve answers" })).toHaveCount(0);

  const header = async (question: string) => {
    const response = await ask(page, key, question);
    expect(response.status(), await response.text()).toBe(200);
    return [response.headers()["x-relay-semantic-cache"], response.headers()["x-relay-request-id"]];
  };
  expect((await header("How do I reset the password of a shop account?"))[0]).toBe("miss");
  const [hit, id] = await header("What is the process for resetting the password of a shop account?");
  expect(hit).toBe("hit");
  expect((await header("How do I not reset the password of a shop account?"))[0]).not.toBe("hit");
  await page.goto(`/app/requests?id=${id}`);
  await expect(page.getByText(/similar question/i).first()).toBeVisible();
  await page.goto("/app/settings");
  await page.getByRole("tab", { name: "Cache" }).click();
  await page.getByRole("button", { name: "Stop all" }).click();
  await page.getByRole("button", { name: "Stop all" }).last().click();
  await expect(cache.getByRole("button", { name: "Observe" })).toBeVisible();
  expect((await header("What is the process for resetting the password of a shop account?"))[0]).toBe("bypass");
});
