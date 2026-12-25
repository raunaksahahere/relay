import { csrfHeaders, errorMessage, toApiError } from "@/lib/api";

export interface RelayMeta {
  request_id: string; provider: string | null; model: string | null; strategy: string | null; attempts: number;
  fallback_count: number; cache: string; cost_usd: string; cost_status: string; latency_ms: number;
  ttft_ms: number | null; trace_id: string | null; simulated: boolean;
}

interface Usage { prompt_tokens: number; completion_tokens: number; total_tokens: number }

export interface ChatResult {
  text: string; meta?: RelayMeta; usage?: Usage; error?: Error; cancelled?: boolean;
  requestId?: string; raw?: unknown;
}

interface Chunk {
  choices?: { delta?: { content?: string } }[];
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

/** Sends a chat request and never throws: failures and cancellation are part of the result. */
export async function sendChat(url: string, body: Record<string, unknown>, signal: AbortSignal, onText: (text: string) => void): Promise<ChatResult> {
  const out: ChatResult = { text: "" };
  try {
    const response = await fetch(url, {
      method: "POST", signal, headers: { "Content-Type": "application/json", ...csrfHeaders() },
      body: JSON.stringify(body.stream ? { ...body, stream_options: { include_usage: true } } : body),
    });
    out.requestId = response.headers.get("x-relay-request-id") ?? undefined;
    if (!response.ok) {
      out.raw = await response.clone().json().catch(() => undefined);
      out.error = await toApiError(response);
      return out;
    }
    if (!body.stream) {
      const data = await response.json();
      return { ...out, raw: data, text: data.choices[0].message.content, usage: data.usage, meta: data.relay };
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
      if (chunk.usage) out.usage = chunk.usage;
      if (chunk.relay) out.meta = chunk.relay;
    }
    if (!finished) out.error = new Error("The connection closed before the answer was complete");
  } catch (error) {
    if (signal.aborted) out.cancelled = true;
    else out.error = new Error(errorMessage(error));
  }
  return out;
}
