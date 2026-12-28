import { deflateSync } from "node:zlib";

import { expect, type Page, test } from "@playwright/test";
import OpenAI from "openai";

import { API, createKey, openDemo, unique } from "./helpers";

const SMALL = "openai-sim/sim-gpt-small";

/** A PNG of one colour. */
function png(side = 64) {
  const chunk = (kind: string, data: Buffer) => {
    const size = Buffer.alloc(4);
    size.writeUInt32BE(data.length);
    return Buffer.concat([size, Buffer.from(kind), data, crc(Buffer.concat([Buffer.from(kind), data]))]);
  };
  const head = Buffer.alloc(13);
  head.writeUInt32BE(side, 0);
  head.writeUInt32BE(side, 4);
  head.set([8, 0, 0, 0, 0], 8);
  const rows = Buffer.alloc((side + 1) * side, 200);
  for (let y = 0; y < side; y++) rows[y * (side + 1)] = 0;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk("IHDR", head), chunk("IDAT", deflateSync(rows)), chunk("IEND", Buffer.alloc(0))]);
}
function crc(data: Buffer) {
  let c = ~0;
  for (const byte of data) {
    c ^= byte;
    for (let i = 0; i < 8; i++) c = (c >>> 1) ^ (c & 1 ? 0xedb88320 : 0);
  }
  const out = Buffer.alloc(4);
  out.writeUInt32BE(~c >>> 0);
  return out;
}
const file = (name: string, side?: number) => ({ name, mimeType: "image/png", buffer: png(side) });

/** Counts what is sent to a model. */
function inference(page: Page) {
  const sent: string[] = [];
  page.on("request", (r) => { if (r.method() === "POST" && r.url().includes("/playground/")) sent.push(r.url()); });
  return sent;
}

test.beforeEach(({ page }) => openDemo(page));

test("an image is chosen, replaced, removed, dropped and only then sent, to the Responses endpoint", async ({ page }) => {
  const sent = inference(page);
  await page.goto("/app/playground");
  await page.getByLabel("Endpoint", { exact: true }).selectOption("responses");
  await page.getByLabel("Model", { exact: true }).selectOption(SMALL);
  await page.getByLabel("Reasoning effort", { exact: true }).selectOption("low");
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles([file("first.png"), file("second.png", 32)]);
  const attached = page.getByRole("list", { name: "Attached images" });
  await expect(attached.getByRole("listitem")).toHaveCount(2);
  await expect(attached).toContainText("64×64");
  await expect(page.getByTestId("estimate")).toContainText("2 images counted at the highest price");
  const chooser = page.waitForEvent("filechooser");
  await page.getByRole("button", { name: "Replace first.png" }).click();
  await (await chooser).setFiles(file("third.png", 96));
  await expect(attached).toContainText("96×96");
  await page.getByRole("button", { name: "Remove second.png" }).press("Enter");
  await expect(attached.getByRole("listitem")).toHaveCount(1);

  const drop = await page.evaluateHandle((data) => {
    const transfer = new DataTransfer();
    transfer.items.add(new File([Uint8Array.from(atob(data), (c) => c.charCodeAt(0))], "dropped.png", { type: "image/png" }));
    return transfer;
  }, png().toString("base64"));
  await page.getByRole("tabpanel").getByTestId("image-input").dispatchEvent("drop", { dataTransfer: drop });
  await expect(attached).toContainText("dropped.png");
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("hello") });
  await expect(page.getByRole("tabpanel").getByTestId("image-input").getByRole("alert")).toContainText("not a PNG or JPEG");
  expect(sent).toEqual([]);

  await page.getByLabel("Message", { exact: true }).fill("What is this?");
  await page.getByLabel("Message", { exact: true }).press("Enter");
  await expect(page.getByTestId("answer")).toContainText("2 image(s) that a simulation cannot see");
  expect(sent).toHaveLength(1);
  expect(sent[0]).toContain("/playground/responses");
  const meta = page.getByTestId("response-meta");
  await expect(meta).toContainText("Responses, not translated");
  await expect(meta).toContainText("of the output tokens");
  expect(await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }]))).not.toContain("base64");

  await meta.getByRole("link", { name: "Inspect routing and trace" }).click();
  const detail = page.getByRole("dialog");
  await expect(detail).toContainText("Responses, not translated");
  await expect(detail).toContainText("2, 1 KB in all. Not stored");
});

test("controls that a model cannot use are off and say why", async ({ page }) => {
  await page.goto("/app/playground");
  await page.getByLabel("Model", { exact: true }).selectOption(SMALL);
  const effort = page.getByLabel("Reasoning effort", { exact: true });
  await expect(effort).toBeDisabled();
  await expect(page.getByText("Only on the Responses endpoint.")).toBeVisible();
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles(file("a.png"));
  await page.getByLabel("Model", { exact: true }).selectOption("ollama-sim/sim-llama");
  await expect(page.getByRole("button", { name: "Add images" })).toBeDisabled();
  await expect(page.getByText("This model does not take images")).toBeVisible();
  await page.getByLabel("Message", { exact: true }).fill("Hi");
  await expect(page.getByRole("button", { name: "Send", exact: true })).toBeDisabled();
  await page.getByRole("button", { name: "Remove a.png" }).click();
  await expect(page.getByRole("button", { name: "Send", exact: true })).toBeEnabled();
  await page.getByLabel("Endpoint", { exact: true }).selectOption("responses");
  await expect(page.getByText("This model has no such setting.")).toBeVisible();
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByTestId("response-meta")).toContainText("Translated to its own format");
});

test("a Responses tool call goes there and back", async ({ page }) => {
  await page.goto("/app/playground");
  await page.getByLabel("Endpoint", { exact: true }).selectOption("responses");
  await page.getByLabel("Model", { exact: true }).selectOption(SMALL);
  await page.getByText("Tools and output format").click();
  await page.getByRole("button", { name: "Use an example tool" }).click();
  await page.getByLabel("Message", { exact: true }).fill("Call get_weather for Pune");
  await page.getByLabel("Message", { exact: true }).press("Enter");
  await expect(page.getByRole("list", { name: "Tool calls" })).toContainText("get_weather");
  await expect(page.getByLabel("Endpoint", { exact: true })).toBeDisabled();
  await page.getByLabel("Result of get_weather").fill("31 degrees");
  await page.getByRole("button", { name: "Send results" }).click();
  await expect(page.getByTestId("answer").last()).toContainText('The tool returned: "31 degrees"');
});

test("Compare names every destination of an image before it is sent", async ({ page }) => {
  const sent = inference(page);
  await page.goto("/app/playground");
  await page.getByRole("tab", { name: "Compare" }).click();
  await expect(page.getByRole("button", { name: /^Run \d requests/ })).toBeDisabled();
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles(file("a.png"));
  const destinations = page.getByTestId("image-destinations");
  await expect(destinations).toContainText("will be sent to");
  await expect(destinations).toContainText("openai-sim/");
  expect(sent).toEqual([]);
  await page.getByRole("button", { name: /^Run \d requests/ }).click();
  await expect(page.getByText(/1 image\(s\) that a simulation cannot see/).first()).toBeVisible();
});

test("an image can be sent from a phone, in light colours", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("theme", "light"));
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/app/playground");
  await page.getByLabel("Model", { exact: true }).selectOption(SMALL);
  await page.getByRole("tabpanel").getByTestId("image-file").setInputFiles(file("photo.png"));
  await expect(page.getByAltText("photo.png")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByTestId("answer")).toContainText("1 image(s)");
});

test("the official JavaScript SDK uses the Responses API unchanged", async ({ page }) => {
  const client = new OpenAI({ apiKey: await createKey(page, `e2e ${unique()}`), baseURL: `${API}/v1`, maxRetries: 0 });
  const image_url = `data:image/png;base64,${png().toString("base64")}`;
  const { data, response } = await client.responses.create({
    model: SMALL, store: false, max_output_tokens: 200, reasoning: { effort: "low" },
    input: [{ role: "user", content: [{ type: "input_text", text: "Look" }, { type: "input_image", image_url, detail: "auto" }] }],
  }).withResponse();
  expect(data.output_text).toContain("1 image(s)");
  expect(data.usage!.output_tokens_details.reasoning_tokens).toBeGreaterThan(0);
  expect(response.headers.get("x-relay-upstream-api")).toBe("responses");

  const parameters = { type: "object", properties: { city: { type: "string" } }, required: ["city"], additionalProperties: false };
  for (const model of [SMALL, "anthropic-sim/sim-claude-small"]) {
    const stream = client.responses.stream({ model, store: false, max_output_tokens: 200, input: "Weather?", tools: [{ type: "function", name: "get_weather", parameters, strict: true }], tool_choice: "required" });
    let args = "";
    for await (const event of stream) if (event.type === "response.function_call_arguments.delta") args += event.delta;
    const call = (await stream.finalResponse()).output.find((i) => i.type === "function_call");
    expect(call?.arguments).toBe(args);
    expect(JSON.parse(args)).toHaveProperty("city");
  }
  await expect(client.responses.create({ model: SMALL, input: "x", previous_response_id: "resp_1" })).rejects.toMatchObject({ status: 400 });
});
