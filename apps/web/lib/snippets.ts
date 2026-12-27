import type { ContentMessage } from "@/types/api";

export interface SnippetInput {
  baseUrl: string;
  key?: string;
  model: string;
  messages: ContentMessage[];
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

export function requestBody(input: SnippetInput): Record<string, unknown> {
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
  const body = JSON.stringify(requestBody(input), null, 2).replaceAll("'", `'\\''`);
  return `curl ${input.baseUrl}/v1/chat/completions \\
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
  const { relay, ...rest } = requestBody(input) as Record<string, unknown>;
  const args = Object.entries(rest).map(([k, v]) => `    ${k}=${python(v)},\n`).join("");
  const extra = relay ? `    extra_body={"relay": ${python(relay)}},\n` : "";
  const calls = Boolean(input.tools?.length);
  const read = input.stream
    ? `for chunk in response:\n    if chunk.choices:\n        ${calls ? "print(chunk.choices[0].delta)" : 'print(chunk.choices[0].delta.content or "", end="")'}`
    : `print(response.choices[0].message${calls ? "" : ".content"})`;
  return `import os

from openai import OpenAI

client = OpenAI(
    base_url="${input.baseUrl}/v1",
    api_key=${input.key ? JSON.stringify(input.key) : 'os.environ["RELAY_API_KEY"]'},
)

response = client.chat.completions.create(
${args}${extra})
${read}`;
}

export function javascriptSnippet(input: SnippetInput): string {
  const body = JSON.stringify(requestBody(input), null, 2);
  const calls = Boolean(input.tools?.length);
  const read = input.stream
    ? `for await (const chunk of response) {\n  ${calls ? "console.log(chunk.choices[0]?.delta);" : 'process.stdout.write(chunk.choices[0]?.delta?.content ?? "");'}\n}`
    : `console.log(response.choices[0].message${calls ? "" : ".content"});`;
  return `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${input.baseUrl}/v1",
  apiKey: ${input.key ? JSON.stringify(input.key) : "process.env.RELAY_API_KEY"},
});

const response = await client.chat.completions.create(${body});
${read}`;
}
