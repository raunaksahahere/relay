import { csrfHeaders, errorMessage, toApiError } from "@/lib/api";
import type { ToolCall } from "@/types/api";

export interface RelayMeta {
  request_id: string; provider: string | null; model: string | null; strategy: string | null; attempts: number;
  fallback_count: number; cache: string; cost_usd: string; cost_status: string; latency_ms: number;
  ttft_ms: number | null; trace_id: string | null; simulated: boolean;
}

interface Usage { prompt_tokens: number; completion_tokens: number; total_tokens: number; reasoning_tokens?: number }

export interface ChatResult {
  text: string; toolCalls?: ToolCall[]; meta?: RelayMeta; usage?: Usage; error?: Error; cancelled?: boolean;
  requestId?: string; raw?: unknown; finish?: string;
  /** The provider's API that answered, when it is not the one that was called. */
  upstreamApi?: string;
  /** Items of the Responses API, to be sent back in the next request. */
  output?: unknown[];
}

export interface ToolDelta { index: number; id?: string; function?: { name?: string; arguments?: string }; extra_content?: Record<string, unknown> }

/** Adds one streamed piece to the call it belongs to. The first piece of a call names it. */
export function addToolDelta(calls: ToolCall[], delta: ToolDelta): void {
  const call = (calls[delta.index] ??= { id: "", type: "function", function: { name: "", arguments: "" } });
  if (delta.id) call.id = delta.id;
  if (delta.function?.name) call.function.name = delta.function.name;
  if (delta.extra_content) call.extra_content = delta.extra_content;
  call.function.arguments += delta.function?.arguments ?? "";
}

interface Chunk {
  choices?: { delta?: { content?: string; tool_calls?: ToolDelta[] }; finish_reason?: string | null }[];
  usage?: Usage | null; relay?: RelayMeta;
  error?: { message: string; code: string };
}

/** Splits a byte stream into the data payloads of its server-sent events. */
export async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const reader = body.pipeThrough(new TextDecoderStream() as ReadableWritablePair<string, Uint8Array>).getReader();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) return;
    buffer += value;
    let cut: number;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const event = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const data = event.split("\n").filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trimStart()).join("\n");
      if (data) yield data;
    }
  }
}

type Send = (url: string, body: Record<string, unknown>, signal: AbortSignal, onText: (text: string) => void, session?: string) => Promise<ChatResult>;

const headersFor = (session?: string) => ({ "Content-Type": "application/json", ...csrfHeaders(), ...(session ? { "X-Relay-Session-Id": session } : {}) });

/** Sends a chat request and never throws: failures and cancellation are part of the result. */
export const sendChat: Send = async (url, body, signal, onText, session) => {
  const out: ChatResult = { text: "" };
  try {
    const response = await fetch(url, {
      method: "POST", signal, headers: headersFor(session),
      body: JSON.stringify(body.stream ? { ...body, stream_options: { include_usage: true } } : body),
    });
    out.requestId = response.headers.get("x-relay-request-id") ?? undefined;
    out.upstreamApi = response.headers.get("x-relay-upstream-api") ?? undefined;
    if (!response.ok) {
      out.raw = await response.clone().json().catch(() => undefined);
      out.error = await toApiError(response);
      return out;
    }
    if (!body.stream) {
      const data = await response.json();
      const message = data.choices[0].message;
      return { ...out, raw: data, text: message.content ?? "", toolCalls: message.tool_calls, usage: data.usage, meta: data.relay, finish: data.choices[0].finish_reason };
    }
    const chunks: Chunk[] = [];
    out.raw = chunks;
    let finished = false;
    for await (const data of readEvents(response.body!)) {
      if (data === "[DONE]") { finished = true; break; }
      const chunk = JSON.parse(data) as Chunk;
      chunks.push(chunk);
      if (chunk.error) { out.error = new Error(chunk.error.message); finished = true; }
      const delta = chunk.choices?.[0]?.delta?.content;
      if (delta) onText((out.text += delta));
      for (const piece of chunk.choices?.[0]?.delta?.tool_calls ?? []) addToolDelta((out.toolCalls ??= []), piece);
      out.finish = chunk.choices?.[0]?.finish_reason ?? out.finish;
      if (chunk.usage) out.usage = chunk.usage;
      if (chunk.relay) out.meta = chunk.relay;
    }
    if (!finished) out.error = new Error("The connection closed before the answer was complete");
  } catch (error) {
    if (signal.aborted) out.cancelled = true;
    else out.error = new Error(errorMessage(error));
  }
  return out;
};

type OutputItem = { type: string; call_id?: string; name?: string; arguments?: string; content?: { type: string; text?: string; refusal?: string }[] };
interface ResponseObject {
  status: string; output: OutputItem[]; error?: { message: string } | null; incomplete_details?: { reason: string } | null;
  usage?: { input_tokens: number; output_tokens: number; total_tokens: number; output_tokens_details?: { reasoning_tokens: number } } | null;
}

/** What a finished Responses object says, in the terms the pages use for both endpoints. */
export function readResponse(r: ResponseObject): Partial<ChatResult> {
  const parts = r.output.filter((i) => i.type === "message").flatMap((i) => i.content ?? []);
  const calls = r.output.filter((i) => i.type === "function_call");
  return {
    text: parts.map((p) => p.text ?? p.refusal ?? "").join(""), output: r.output,
    toolCalls: calls.length ? calls.map((c) => ({ id: c.call_id ?? "", type: "function", function: { name: c.name ?? "", arguments: c.arguments ?? "" } })) : undefined,
    usage: r.usage ? { prompt_tokens: r.usage.input_tokens, completion_tokens: r.usage.output_tokens, total_tokens: r.usage.total_tokens, reasoning_tokens: r.usage.output_tokens_details?.reasoning_tokens } : undefined,
    finish: r.incomplete_details?.reason ?? r.status,
    error: r.status === "failed" ? new Error(r.error?.message ?? "The answer failed") : undefined,
  };
}

/** The same as sendChat for the Responses endpoint, whose streams are named events. */
export const sendResponse: Send = async (url, body, signal, onText, session) => {
  let out: ChatResult = { text: "" };
  try {
    const response = await fetch(url, { method: "POST", signal, headers: headersFor(session), body: JSON.stringify(body) });
    out.requestId = response.headers.get("x-relay-request-id") ?? undefined;
    out.upstreamApi = response.headers.get("x-relay-upstream-api") ?? undefined;
    if (!response.ok) {
      out.raw = await response.clone().json().catch(() => undefined);
      out.error = await toApiError(response);
      return out;
    }
    if (!body.stream) {
      const data = (await response.json()) as ResponseObject;
      return { ...out, raw: data, ...readResponse(data) };
    }
    const events: unknown[] = [];
    out.raw = events;
    for await (const data of readEvents(response.body!)) {
      const event = JSON.parse(data) as { type: string; delta?: string; message?: string; response?: ResponseObject };
      events.push(event);
      if (event.type === "response.output_text.delta" || event.type === "response.refusal.delta") onText((out.text += event.delta ?? ""));
      else if (["response.completed", "response.incomplete", "response.failed"].includes(event.type) && event.response) return { ...out, ...readResponse(event.response) };
      else if (event.type === "error") return { ...out, error: new Error(event.message ?? "The stream failed") };
    }
    out.error = new Error("The connection closed before the answer was complete");
  } catch (error) {
    if (signal.aborted) out = { ...out, cancelled: true };
    else out.error = new Error(errorMessage(error));
  }
  return out;
};
