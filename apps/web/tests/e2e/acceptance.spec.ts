import { spawn } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

import { expect, test } from "@playwright/test";

import { API, openDemo, unique } from "./helpers";

// The real command-line program. The agent it starts is simulated: it says its version and sends one request.
const AGENT = `#!${process.execPath}
if (process.argv.includes("--version")) { console.log("2.1.200 (Claude Code)"); process.exit(0); }
const [name, model] = process.argv.slice(-2);
const env = process.env;
fetch(env.ANTHROPIC_BASE_URL + "/v1/messages", {
  method: "POST",
  headers: { authorization: "Bearer " + (env.ANTHROPIC_AUTH_TOKEN ?? env.ANTHROPIC_API_KEY), "content-type": "application/json", "anthropic-version": "2023-06-01" },
  body: JSON.stringify({ model, max_tokens: 40, messages: [], relay: { prompt: { name, version: 1, variables: { question: "Why?" } } } }),
}).then(async (r) => { console.log(JSON.stringify({ status: r.status, id: r.headers.get("x-relay-request-id"), prompt: r.headers.get("x-relay-prompt"), body: await r.json() })); process.exit(r.ok ? 0 : 7); });
`;

test("a terminal is connected, runs a version of a prompt, and loses access when its key is revoked", async ({ page }) => {
  test.setTimeout(300_000); // the first run builds the program
  // From tests/e2e. Not __dirname, which does not exist where Node loads this file as a module.
  const CLI = process.env.RELAY_CLI ?? resolve(test.info().config.rootDir, "../../../../relay");
  const home = mkdtempSync(join(tmpdir(), "relay-e2e-"));
  mkdirSync(join(home, "bin"));
  writeFileSync(join(home, "bin/claude"), AGENT);
  chmodSync(join(home, "bin/claude"), 0o755);
  const cli = (args: string[], seen: (text: string) => void = () => {}) => new Promise<{ code: number | null; out: string; err: string }>((done) => {
    const env = { ...process.env, PATH: `${join(home, "bin")}:${process.env.PATH}`, HOME: home, XDG_CONFIG_HOME: join(home, "config"), CARGO_HOME: process.env.CARGO_HOME ?? `${process.env.HOME}/.cargo`, RUSTUP_HOME: process.env.RUSTUP_HOME ?? `${process.env.HOME}/.rustup`, RELAY_URL: API, RELAY_CREDENTIAL_STORE: "file" };
    const child = spawn(CLI, args, { cwd: home, env, stdio: ["ignore", "pipe", "pipe"] });
    let out = "", err = "";
    child.stdout.on("data", (d) => { out += d; });
    child.stderr.on("data", (d) => { err += d; seen(err); });
    child.on("close", (code) => done({ code, out, err }));
  });

  await openDemo(page);
  const name = `e2e-${unique()}`;
  await page.goto("/app/prompts");
  await page.getByRole("button", { name: "New prompt" }).first().click();
  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create" }).click();
  await page.getByRole("textbox", { name: "Message 1", exact: true }).fill("Answer briefly.");
  await page.getByRole("button", { name: "Publish version 1" }).click();
  await expect(page.getByRole("button", { name: "Publish version 2" })).toBeVisible();

  expect((await cli(["--json", "whoami"])).code).toBe(4);
  let show: (code: string) => void;
  const code = new Promise<string>((r) => { show = r; });
  const login = cli(["--json", "login", "--no-browser"], (text) => { const found = /show the code ([A-Z]{4}-[A-Z]{4})/.exec(text); if (found?.[1]) show(found[1]); });
  await page.goto(`/app/cli?code=${await code}`);
  await page.getByLabel("Daily limit in USD").fill("0.5");
  await page.getByRole("button", { name: "Approve" }).click();
  expect((await login).code).toBe(0);
  const me = JSON.parse((await cli(["--json", "whoami"])).out);

  const model = "openai-sim/sim-gpt-small";
  const run = (prompt: string) => cli(["launch", "claude", "--model", model, "--yes", "--", prompt, model]);
  const done = await run(name);
  expect(done.code, done.err).toBe(0);
  const answer = JSON.parse(done.out.split("\n").find((l) => l.startsWith("{"))!);
  expect(answer).toMatchObject({ status: 200, prompt: `${name}@1`, body: { type: "message", role: "assistant" } });
  // What fails comes back as the agent's own exit code, and is recorded too.
  expect((await run("no-such-prompt")).code).toBe(7);

  const seen = JSON.parse((await cli(["--json", "request", answer.id])).out);
  expect(JSON.stringify(seen)).toContain(model);
  await page.goto(`/app/requests?id=${answer.id}`);
  const details = page.getByRole("dialog");
  await expect(details.getByRole("link", { name: `${name}, version 1` })).toBeVisible();
  await expect(details.getByText(model).first()).toBeVisible();
  await expect(details.getByText(/\$0\.0\d+/).first()).toBeVisible();

  await page.goto("/app/keys");
  await page.getByRole("button", { name: `Revoke ${me.key.name}` }).first().click();
  await page.getByRole("button", { name: "Revoke key" }).click();
  await expect(page.getByText("Key revoked")).toBeVisible();
  expect((await cli(["--json", "whoami"])).code).toBe(4);
  expect((await run(name)).code).toBe(4);
  rmSync(home, { recursive: true });
});
