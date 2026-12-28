import { hideImages } from "@/lib/images";
import type { ContentMessage, ContentPart } from "@/types/api";

export interface SnippetInput {
  baseUrl: string;
  key?: string;
  model: string;
  messages: (Omit<ContentMessage, "content"> & { content: string | null | ContentPart[] })[];
  /** "responses" sends `input` and `instructions` instead of `messages`. */
  endpoint?: "chat" | "responses";
  input?: unknown[];
  instructions?: string;
  effort?: string;
  tools?: unknown[];
  toolChoice?: string;
  responseFormat?: Record<string, unknown>;
  temperature?: number;
  maxTokens?: number;
  stream?: boolean;
  strategy?: string;
  cache?: string;
}

const PLACEHOLDER = "$RELAY_API_KEY";

function relayOptions({ strategy, cache }: SnippetInput) {
  const options = { ...(strategy ? { strategy } : {}), ...(cache && cache !== "default" ? { cache } : {}) };
  return Object.keys(options).length ? options : undefined;
}

/** Chat Completions wraps a function definition, the Responses API does not. Either is accepted. */
function flatTool(tool: unknown): unknown {
  const { function: inner, ...rest } = tool as { function?: Record<string, unknown> };
  return inner ? { ...rest, ...inner } : tool;
}

function responsesBody(input: SnippetInput): Record<string, unknown> {
  const { type, json_schema } = (input.responseFormat ?? {}) as { type?: string; json_schema?: Record<string, unknown> };
  return {
    model: input.model,
    input: input.input ?? input.messages,
    ...(input.instructions ? { instructions: input.instructions } : {}),
    store: false,
    ...(input.temperature !== undefined ? { temperature: input.temperature } : {}),
    ...(input.maxTokens !== undefined ? { max_output_tokens: input.maxTokens } : {}),
    ...(input.stream ? { stream: true } : {}),
    ...(input.effort ? { reasoning: { effort: input.effort } } : {}),
    ...(input.tools?.length ? { tools: input.tools.map(flatTool) } : {}),
    ...(input.tools?.length && input.toolChoice ? { tool_choice: input.toolChoice } : {}),
    ...(type ? { text: { format: { type, ...json_schema } } } : {}),
    ...(input.strategy ? { relay: { strategy: input.strategy } } : {}),
  };
}

export function requestBody(input: SnippetInput): Record<string, unknown> {
  if (input.endpoint === "responses") return responsesBody(input);
  const relay = relayOptions(input);
  return {
    model: input.model,
    messages: input.messages,
    ...(input.temperature !== undefined ? { temperature: input.temperature } : {}),
    ...(input.maxTokens !== undefined ? { max_tokens: input.maxTokens } : {}),
    ...(input.stream ? { stream: true } : {}),
    ...(input.tools?.length ? { tools: input.tools } : {}),
    ...(input.tools?.length && input.toolChoice ? { tool_choice: input.toolChoice } : {}),
    ...(input.responseFormat ? { response_format: input.responseFormat } : {}),
    ...(relay ? { relay } : {}),
  };
}

export function curl(input: SnippetInput): string {
  // Inside single quotes only the quote itself needs escaping.
  const body = JSON.stringify(hideImages(requestBody(input)), null, 2).replaceAll("'", `'\\''`);
  return `curl ${input.baseUrl}/v1/${input.endpoint === "responses" ? "responses" : "chat/completions"} \\
  -H "Authorization: Bearer ${input.key ?? PLACEHOLDER}" \\
  -H "Content-Type: application/json" \\
  -d '${body}'`;
}

/** JSON is valid Python apart from its three literals. */
function python(value: unknown, indent = 4): string {
  const pad = " ".repeat(indent);
  if (value === true) return "True";
  if (value === false) return "False";
  if (value === null) return "None";
  if (Array.isArray(value)) return `[\n${value.map((v) => `${pad}    ${python(v, indent + 4)},\n`).join("")}${pad}]`;
  if (typeof value === "object") return `{${Object.entries(value as object).map(([k, v]) => `${JSON.stringify(k)}: ${python(v, indent)}`).join(", ")}}`;
  return JSON.stringify(value);
}

export function pythonSnippet(input: SnippetInput): string {
  const { relay, ...rest } = hideImages(requestBody(input));
  const args = Object.entries(rest).map(([k, v]) => `    ${k}=${python(v)},\n`).join("");
  const extra = relay ? `    extra_body={"relay": ${python(relay)}},\n` : "";
  const calls = Boolean(input.tools?.length);
  const responses = input.endpoint === "responses";
  const read = responses
    ? input.stream ? 'for event in response:\n    if event.type == "response.output_text.delta":\n        print(event.delta, end="")' : `print(response.${calls ? "output" : "output_text"})`
    : input.stream
    ? `for chunk in response:\n    if chunk.choices:\n        ${calls ? "print(chunk.choices[0].delta)" : 'print(chunk.choices[0].delta.content or "", end="")'}`
    : `print(response.choices[0].message${calls ? "" : ".content"})`;
  return `import os

from openai import OpenAI

client = OpenAI(
    base_url="${input.baseUrl}/v1",
    api_key=${input.key ? JSON.stringify(input.key) : 'os.environ["RELAY_API_KEY"]'},
)

response = client.${responses ? "responses" : "chat.completions"}.create(
${args}${extra})
${read}`;
}

export function javascriptSnippet(input: SnippetInput): string {
  const body = JSON.stringify(hideImages(requestBody(input)), null, 2);
  const responses = input.endpoint === "responses";
  const calls = Boolean(input.tools?.length);
  const read = responses
    ? input.stream ? 'for await (const event of response) {\n  if (event.type === "response.output_text.delta") process.stdout.write(event.delta);\n}' : `console.log(response.${calls ? "output" : "output_text"});`
    : input.stream
    ? `for await (const chunk of response) {\n  ${calls ? "console.log(chunk.choices[0]?.delta);" : 'process.stdout.write(chunk.choices[0]?.delta?.content ?? "");'}\n}`
    : `console.log(response.choices[0].message${calls ? "" : ".content"});`;
  return `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${input.baseUrl}/v1",
  apiKey: ${input.key ? JSON.stringify(input.key) : "process.env.RELAY_API_KEY"},
});

const response = await client.${responses ? "responses" : "chat.completions"}.create(${body});
${read}`;
}
