import { describe, expect, it } from "vitest";

import { safeNext } from "@/features/auth";
import { parsePercents } from "@/features/budgets";
import { parseSetting, responseInput } from "@/features/playground";
import { outcome } from "@/features/lab";
import { upperBound } from "@/features/compare";
import { choiceFor, choiceProblems, manualOffer, modelBody } from "@/features/providers/shared";
import { freeSlug, slugOf } from "@/features/providers/wizard";
import { conditionText, type Draft, groupsOf, validatePolicy } from "@/features/routing";
import { endpointText } from "@/features/trace";
import { ago, count, duration, label, money, percent } from "@/lib/format";
import { fileProblem, hideImages, IMAGE_LIMITS, imageTokens } from "@/lib/images";
import { curl, javascriptSnippet, pythonSnippet, requestBody } from "@/lib/snippets";
import { addToolDelta, readEvents, readResponse } from "@/lib/stream";
import type { Model, Price, Provider, ToolCall } from "@/types/api";

describe("format", () => {
  it("keeps small amounts distinguishable from zero", () => {
    expect(money(0)).toBe("$0.00");
    expect(money(1)).toBe("$0.000001");
    expect(money(12_345)).toBe("$0.0123");
    expect(money(14_000_000)).toBe("$14.00");
    expect(money(null)).toBe("–");
  });
  it("never rounds a failure away", () => {
    expect(percent(0.9998)).toBe("99.98%");
    expect(percent(1)).toBe("100%");
    expect(percent(0)).toBe("0%");
  });
  it("picks readable units", () => {
    expect([0, 0.9, 250, 1500, 65_000].map(duration)).toEqual(["0 ms", "0.9 ms", "250 ms", "1.50 s", "1m 5s"]);
    expect(count(99_999)).toBe("99,999");
    expect(count(1_200_000)).toBe("1.2M");
    expect(label("rate_limited")).toBe("Rate limited");
  });
  it("describes past and future", () => {
    const now = Date.parse("2026-01-01T12:00:00Z");
    expect(ago("2026-01-01T11:55:00Z", now)).toBe("5m ago");
    expect(ago("2026-01-02T12:00:00Z", now)).toBe("in 1d");
    expect(ago(null)).toBe("never");
  });
});

describe("snippets", () => {
  const base = { baseUrl: "http://x", model: "relay/auto", messages: [{ role: "user", content: "it's" }] };
  it("survives single quotes in a shell", () => expect(curl(base)).toContain(`it'\\''s`));
  it("writes Python literals and passes Relay options through extra_body", () => {
    const code = pythonSnippet({ ...base, stream: true, cache: "bypass" });
    expect(code).toContain("stream=True");
    expect(code).toContain('extra_body={"relay": {"cache": "bypass"}}');
  });
  it("leaves out what was not chosen", () => {
    expect(requestBody({ ...base, cache: "default", strategy: "" })).toEqual({ model: "relay/auto", messages: base.messages });
    expect(javascriptSnippet(base)).toContain('baseURL: "http://x/v1"');
  });
});

describe("tools", () => {
  it("rebuilds parallel calls from interleaved stream pieces", () => {
    const calls: ToolCall[] = [];
    addToolDelta(calls, { index: 0, id: "a", function: { name: "f", arguments: "" } });
    addToolDelta(calls, { index: 1, id: "b", function: { name: "g", arguments: "{}" } });
    addToolDelta(calls, { index: 0, function: { arguments: '{"x":' } });
    addToolDelta(calls, { index: 0, function: { arguments: "1}" } });
    expect(calls.map((c) => [c.id, c.function.name, c.function.arguments])).toEqual([["a", "f", '{"x":1}'], ["b", "g", "{}"]]);
  });
  it("says why a setting cannot be sent", () => {
    expect(parseSetting("", "tools")).toEqual({});
    expect(parseSetting("{}", "tools").error).toBe("Tools must be a JSON array");
    expect(parseSetting("[", "schema").error).toBe("Not valid JSON");
    expect(parseSetting("", "schema").error).toBe("Enter a JSON schema");
  });
  it("sends tool choice only with tools", () => {
    const base = { baseUrl: "http://x", model: "m", messages: [{ role: "user", content: "hi" }] };
    expect(requestBody({ ...base, toolChoice: "required" })).not.toHaveProperty("tool_choice");
    expect(requestBody({ ...base, tools: [{}], toolChoice: "required" }).tool_choice).toBe("required");
  });
});

describe("safeNext", () => {
  it.each([["/app/keys", "/app/keys"], ["//evil.example", "/app"], ["/\\evil.example", "/app"], ["https://evil.example", "/app"], [null, "/app"]])("%s -> %s", (input, expected) => expect(safeNext(input)).toBe(expected));
});

describe("validation", () => {
  it("accepts only whole percentages", () => {
    expect(parsePercents("50, 80")).toEqual([50, 80]);
    expect(parsePercents("0")).toBeNull();
    expect(parsePercents("50, x")).toBeNull();
  });
  const good: Draft = { alias: "relay/a", description: "", strategy: "priority", weights: { cost: 0, latency: 0, errors: 0, availability: 0 }, max_retries: 1, max_fallbacks: 1, deadline_ms: 1000, attempt_timeout_ms: 500, fallback_on_timeout: true, local_only: false, enabled: true, rules: [{ model_id: "m", weight: 1, conditions: {} }] };
  it("mirrors the policy rules of the API", () => {
    expect(validatePolicy(good)).toEqual([]);
    expect(validatePolicy({ ...good, alias: "Auto" })).toHaveLength(1);
    expect(validatePolicy({ ...good, attempt_timeout_ms: 2000 })).toHaveLength(1);
    expect(validatePolicy({ ...good, strategy: "balanced" })).toHaveLength(1);
    expect(validatePolicy({ ...good, rules: [] })).toHaveLength(1);
    expect(validatePolicy({ ...good, rules: [{ model_id: "m", weight: 1, conditions: { min_input_tokens: 5, max_input_tokens: 4 } }] })).toHaveLength(1);
  });
  it("puts conditions into words", () => {
    expect(conditionText({})).toBe("");
    expect(conditionText({ min_input_tokens: 0, tools: false, projects: ["a", "b"] })).toBe("from 0 input tokens, not with tools, project a or b");
  });
});

describe("outcome", () => {
  const base = { status: "success", fallback_count: 0, attempt_count: 1, cache_status: "miss", error_code: null };
  it("says what happened, not more", () => {
    expect(outcome(base)).toBe("First provider answered");
    expect(outcome({ ...base, fallback_count: 1, attempt_count: 3 })).toMatch(/second provider/);
    expect(outcome({ ...base, status: "interrupted" })).toMatch(/Lost midway/);
    expect(outcome({ ...base, status: "budget_rejected", attempt_count: 0 })).toMatch(/Refused before/);
  });
});

describe("readEvents", () => {
  it("joins events split across network chunks, even inside a character", async () => {
    const bytes = new TextEncoder().encode('data: {"a":"é"}\n\n: ping\n\ndata: [DONE]\n\n');
    const cut = bytes.indexOf(0xc3) + 1;
    const body = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(bytes.slice(0, cut)); c.enqueue(bytes.slice(cut)); c.close(); } });
    const seen: string[] = [];
    for await (const e of readEvents(body)) seen.push(e);
    expect(seen).toEqual(['{"a":"é"}', "[DONE]"]);
  });
});

describe("provider setup", () => {
  it("suggests an identity that is valid and free", () => {
    expect(slugOf("  My GPU (EU) ")).toBe("my-gpu-eu");
    expect(freeSlug("Groq", ["groq", "groq-2"])).toBe("groq-3");
    expect(freeSlug("New", [])).toBe("new-2");
    expect(freeSlug("???", [])).toBe("provider");
  });
  it("never treats an unknown price as free", () => {
    const offer = manualOffer("m", "chat");
    const hosted = choiceFor(offer, [], false);
    expect(hosted.price.basis).toBe("none");
    expect(modelBody("m", "chat", hosted).price).toBeFalsy();
    expect(choiceFor(offer, [], true).price.basis).toBe("free");
  });
  it("wants different names for two models", () => {
    const offers = new Map([["a", manualOffer("a", "chat")], ["b", manualOffer("b", "chat")]]);
    const a = choiceFor(offers.get("a")!, [], true);
    expect(choiceProblems(offers, { a, b: { ...a } })).not.toEqual([]);
    expect(choiceProblems(offers, { a, b: choiceFor(offers.get("b")!, [a.name], true) })).toEqual([]);
  });
});

describe("compare", () => {
  const price = { input_micro_per_mtok: 1_000_000, output_micro_per_mtok: 2_000_000, long_context_threshold: 100, long_input_micro_per_mtok: 3_000_000, long_output_micro_per_mtok: 4_000_000 } as Price;
  it("bounds the cost, or says that it cannot", () => {
    expect(upperBound({ price }, 40, 100)).toBe(218);
    expect(upperBound({ price }, 400, 100)).toBe(108 * 3 + 400);
    expect(upperBound({ price: null }, 40, 100)).toBeNull();
    expect(upperBound(undefined, 40, 100)).toBeNull();
  });
});

describe("policy groups", () => {
  it("offers only enabled chat models", () => {
    const model = (id: string, more: Partial<Model> = {}) => ({ id, kind: "chat", enabled: true, supports_tools: false, price: null, ...more }) as Model;
    const local = { slug: "gpu", enabled: true, is_local: true, models: [model("a", { supports_tools: true }), model("b", { enabled: false }), model("c", { kind: "embedding" })] } as unknown as Provider;
    const off = { slug: "off", enabled: false, is_local: true, models: [model("d")] } as unknown as Provider;
    expect(groupsOf([local, off])).toEqual([
      { name: "Local models", ids: ["a"] },
      { name: "Models that can call tools", ids: ["a"] },
      { name: "All of gpu", ids: ["a"] },
    ]);
  });
});

describe("images", () => {
  const png = { name: "a.png", type: "image/png", size: 1000 };
  it("says why a file cannot be attached", () => {
    expect(fileProblem(png, [])).toBeNull();
    expect(fileProblem({ ...png, type: "image/svg+xml" }, [])).toContain("not a PNG or JPEG");
    expect(fileProblem({ ...png, size: IMAGE_LIMITS.bytes + 1 }, [])).toContain("per image");
    expect(fileProblem(png, Array(IMAGE_LIMITS.count).fill({ bytes: 1 }))).toContain("At most 10");
    expect(fileProblem(png, [{ bytes: IMAGE_LIMITS.totalBytes }])).toContain("together");
  });
  it("bounds tokens as the gateway does", () => {
    expect(imageTokens({ method: "fixed", tokens: 2240 }, { width: 1, height: 1 })).toBe(2240);
    expect(imageTokens({ method: "patches", size: 28, max: 4784 }, { width: 57, height: 28 })).toBe(3);
    expect(imageTokens({ method: "patches", size: 32, max: 10, percent: 250 }, { width: 8000, height: 8000 })).toBe(25);
  });
  it("keeps image bytes out of examples", () => {
    const body = { image_url: { url: "data:image/png;base64,AAAA" }, text: "data:image" };
    expect(hideImages(body)).toEqual({ image_url: { url: "data:image/png;base64,YOUR_IMAGE" }, text: "data:image" });
    expect(curl({ baseUrl: "http://r", model: "m", messages: [{ role: "user", content: [{ type: "image_url", image_url: { url: "data:image/png;base64,SECRET" } }] }] })).not.toContain("SECRET");
  });
});

describe("Responses", () => {
  const image = { id: "1", name: "a.png", type: "image/png", bytes: 1, width: 1, height: 1, url: "data:image/png;base64,AA", detail: "auto" as const };
  it("sends the conversation as items, and answers back as they came", () => {
    const items = [{ type: "reasoning", encrypted_content: "x" }, { type: "function_call", call_id: "c" }];
    expect(responseInput([
      { role: "user", content: "Look", images: [image] }, { role: "assistant", content: "", items },
      { role: "tool", content: "18", tool_call_id: "c" }, { role: "user", content: "And?" },
    ])).toEqual([
      { role: "user", content: [{ type: "input_text", text: "Look" }, { type: "input_image", image_url: image.url, detail: "auto" }] },
      ...items, { type: "function_call_output", call_id: "c", output: "18" }, { role: "user", content: "And?" },
    ]);
  });
  it("writes this endpoint's own fields", () => {
    const body = requestBody({
      baseUrl: "", model: "m", messages: [], endpoint: "responses", input: [], instructions: "Be brief", effort: "low", maxTokens: 50, cache: "bypass",
      tools: [{ type: "function", function: { name: "f", parameters: {} } }], responseFormat: { type: "json_schema", json_schema: { name: "s", schema: {} } },
    });
    expect(body).toEqual({
      model: "m", input: [], instructions: "Be brief", store: false, max_output_tokens: 50, reasoning: { effort: "low" },
      tools: [{ type: "function", name: "f", parameters: {} }], text: { format: { type: "json_schema", name: "s", schema: {} } },
    });
  });
  it("reads text, refusals, calls and failures", () => {
    const answer = readResponse({ status: "completed", output: [{ type: "reasoning" }, { type: "message", content: [{ type: "output_text", text: "Hi" }] }, { type: "function_call", call_id: "c", name: "f", arguments: "{}" }] });
    expect(answer).toMatchObject({ text: "Hi", finish: "completed", toolCalls: [{ id: "c", function: { name: "f", arguments: "{}" } }] });
    expect(readResponse({ status: "failed", output: [], error: { message: "Broke off" } }).error?.message).toBe("Broke off");
    expect(readResponse({ status: "incomplete", output: [], incomplete_details: { reason: "max_output_tokens" } })).toMatchObject({ finish: "max_output_tokens", error: undefined });
  });
  it("names the endpoint, and a translation where there was one", () => {
    expect(endpointText({})).toBe("Chat Completions");
    expect(endpointText({ endpoint: "responses", upstream_api: "responses" })).toBe("Responses, not translated");
    expect(endpointText({ endpoint: "responses", upstream_api: "chat" })).toContain("translated to the provider's chat format");
    expect(endpointText({ endpoint: "messages", upstream_api: "messages" })).toBe("Messages, not translated");
    expect(endpointText({ endpoint: "messages", upstream_api: "chat" })).toContain("Messages, translated to");
    expect(endpointText({ upstream_api: "responses" })).toBe("Chat Completions, translated to the Responses API");
  });
});
