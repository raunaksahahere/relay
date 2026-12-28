import type { NextRequest } from "next/server";

/**
 * Forwards dashboard calls to the API, so the browser has one origin and the session
 * cookie never crosses sites. Read at request time: one image works in any environment.
 */
const HOP = ["connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding", "host"];
/** The body is held in memory while it is forwarded. The API has its own, lower limits. */
const MAX_BODY_BYTES = 32_000_000;

async function forward(request: NextRequest): Promise<Response> {
  const base = process.env.API_INTERNAL_URL ?? "http://127.0.0.1:8000";
  const target = new URL(request.nextUrl.pathname + request.nextUrl.search, base);
  const headers = new Headers(request.headers);
  for (const name of HOP) headers.delete(name);
  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  if (Number(request.headers.get("content-length")) > MAX_BODY_BYTES) {
    return Response.json({ error: { message: "The request body is too large", type: "invalid_request_error", code: "request_too_large" } }, { status: 413 });
  }
  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: request.method,
      headers,
      body: hasBody ? await request.arrayBuffer() : undefined,
      signal: request.signal, // a closed tab cancels the upstream generation
      redirect: "manual",
      cache: "no-store",
    });
  } catch (error) {
    if (request.signal.aborted) return new Response(null, { status: 499 });
    console.error("api proxy:", error instanceof Error ? error.message : "unknown error");
    return Response.json(
      { error: { message: "The Relay API is unreachable", type: "service_unavailable", code: "api_unreachable" } },
      { status: 503 },
    );
  }
  const out = new Headers(upstream.headers);
  for (const name of HOP) out.delete(name);
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

export { forward as DELETE, forward as GET, forward as PATCH, forward as POST, forward as PUT };
