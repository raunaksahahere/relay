"use client";

import { ExternalLink } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { providerColor } from "@/components/charts";
import { CopyButton, Definition, Loaded, SimulatedBadge, StatusBadge, ToolCalls } from "@/components/common";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useConfig, useTeamQuery } from "@/hooks/use-session";
import { count, dateTime, duration, label, money, percent } from "@/lib/format";
import { semanticText } from "@/lib/semantic";
import { size } from "@/lib/images";
import { cn } from "@/lib/utils";
import type { Attempt, Candidate, Decision, RequestDetail, TimelineStep, ContentMessage } from "@/types/api";

/** Attempts on the request's own clock, drawn from recorded start times and durations. */
export function Waterfall({ total, overhead, attempts }: { total: number; overhead?: number | null; attempts: Attempt[] }) {
  const end = Math.max(total, ...attempts.map((a) => a.started_ms + a.latency_ms), 1);
  const at = (ms: number) => `${Math.min(100, (ms / end) * 100)}%`;
  return (
    <div>
      <div className="mb-2 flex justify-between text-[11px] text-muted-foreground tabular-nums" aria-hidden><span>0 ms</span><span>{duration(end / 2)}</span><span>{duration(end)}</span></div>
      <ol className="space-y-2.5">
        <li className="text-xs">
          <p className="mb-1 flex justify-between gap-2"><span>Request</span><span className="tabular-nums">{duration(total)}</span></p>
          <div className="h-2 rounded-[3px] bg-muted-foreground/35" style={{ width: at(total) }} />
        </li>
        {attempts.map((a) => (
          <li key={a.attempt_no} className="text-xs">
            <p className="mb-1 flex justify-between gap-2">
              <span className="truncate">{a.attempt_no === 0 ? "Semantic cache lookup: " : `${a.attempt_no}. `}{a.provider}/{a.model}{a.upstream_provider && <span className="text-muted-foreground"> via {a.upstream_provider}</span>}{a.is_fallback && " (fallback)"}{a.is_probe && " (probe)"}</span>
              <span className={cn("shrink-0 tabular-nums", a.status === "failed" && "text-destructive")}>{a.status === "failed" && `${label(a.error_class)}, `}{duration(a.latency_ms)}</span>
            </p>
            <div className="relative h-2 rounded-[3px] bg-accent">
              <div className="absolute h-full min-w-0.5 rounded-[3px]" style={{
                left: at(a.started_ms), width: at(a.latency_ms),
                background: a.status === "failed" ? "repeating-linear-gradient(135deg, var(--destructive) 0 4px, transparent 4px 6px)" : providerColor(a.provider),
              }} />
              {a.ttft_ms != null && <span className="absolute -top-0.5 h-3 w-0.5 bg-foreground" style={{ left: at(a.started_ms + a.ttft_ms) }} title={`First token after ${duration(a.ttft_ms)}`} />}
            </div>
          </li>
        ))}
      </ol>
      {overhead != null && <p className="mt-3 text-xs text-muted-foreground">Relay added {duration(overhead)}. The rest is provider time and retry backoff.</p>}
    </div>
  );
}

const need = (name: string) => label(name.replace(/^supports_/, "")).toLowerCase();
const SOURCE: Record<string, string> = { admin: "set by an administrator", live: "observed", discovery: "from the provider's model list", documentation: "documented", fixture: "simulated", unknown: "assumed" };

/** Whether a model has what the request needs, and how Relay knows. */
function Needs({ candidate: c }: { candidate: Candidate }) {
  const entries = Object.entries(c.capabilities ?? {});
  if (!entries.length) return null;
  return <p className="mt-1 text-xs text-muted-foreground">{entries.map(([name, v]) => `${need(name)}: ${v.available ? "yes" : "no"} (${SOURCE[v.source] ?? v.source})`).join(", ")}</p>;
}

export function DecisionTable({ decision }: { decision: Partial<Decision> }) {
  if (!decision.candidates?.length) return <p className="text-sm text-muted-foreground">No routing decision was made: the request ended before routing.</p>;
  const eligible = decision.candidates.filter((c) => !c.excluded).sort((a, b) => (a.rank ?? 99) - (b.rank ?? 99));
  const excluded = decision.candidates.filter((c) => c.excluded);
  return (
    <div className="space-y-4">
      <p className="text-sm">
        <span className="font-mono text-[13px]">{decision.alias}</span> with strategy <strong className="font-medium">{label(decision.strategy).toLowerCase()}</strong>
        {decision.selected ? <> ranked <span className="font-mono text-[13px]">{decision.selected}</span> first.</> : <> found no eligible model.</>}
      </p>
      {!!decision.required?.length && <p className="text-sm text-muted-foreground">The request needs {decision.required.map(need).join(", ")}.</p>}
      <ol className="space-y-2">
        {eligible.map((c) => (
          <li key={`${c.provider}/${c.model}`} className="rounded-md border p-3">
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="w-5 text-muted-foreground tabular-nums">{c.rank}</span>
              <span className="size-2 rounded-[2px]" style={{ background: providerColor(c.provider) }} aria-hidden />
              <span className="font-mono text-[13px]">{c.provider}/{c.model}</span>
              <span className="ml-auto flex gap-1.5"><StatusBadge status={c.health} />{c.breaker !== "closed" && <StatusBadge status={c.breaker} text={`Circuit ${label(c.breaker).toLowerCase()}`} />}</span>
            </div>
            <p className="mt-1.5 pl-7 text-xs text-muted-foreground tabular-nums">
              up to {money(c.estimated_micro)} · {c.latency_ms == null ? "no latency data" : `${duration(c.latency_ms)} typical`} · {percent(c.error_rate)} errors · {c.samples} samples
            </p>
            {(c.upstream_api || c.image_tokens) && <p className="mt-1 pl-7 text-xs text-muted-foreground">{[c.upstream_api === "responses" && "over its Responses API", c.upstream_api === "messages" && "over its Messages API", c.image_tokens && `images counted as up to ${count(c.image_tokens)} tokens (${c.image_estimate === "documented" ? "the provider's formula" : "an upper limit"})`].filter(Boolean).join(" · ")}</p>}
            <div className="pl-7"><Needs candidate={c} /></div>
            {c.score != null && Object.keys(c.parts).length > 0 && (
              <div className="mt-2 pl-7 text-xs">
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1 sm:grid-cols-4">
                {Object.entries(c.parts).map(([k, v]) => (
                  <div key={k}>
                    <dt className="flex justify-between text-muted-foreground"><span>{label(k)}</span><span className="tabular-nums">{v.toFixed(2)}</span></dt>
                    <dd className="mt-0.5 h-1 rounded-full bg-accent"><div className="h-full rounded-full bg-foreground/60" style={{ width: `${v * 100}%` }} /></dd>
                  </div>
                ))}
              </dl>
              <p className="pt-1.5">Score <strong className="font-medium tabular-nums">{c.score.toFixed(3)}</strong></p>
              </div>
            )}
          </li>
        ))}
      </ol>
      {excluded.length > 0 && (
        <div>
          <p className="mb-1.5 text-xs text-muted-foreground">Not eligible</p>
          <ul className="divide-y rounded-md border text-sm">
            {excluded.map((c) => (
              <li key={`${c.provider}/${c.model}`} className="px-3 py-2"><div className="flex flex-wrap justify-between gap-x-4">
                <span className="font-mono text-[13px]">{c.provider}/{c.model}</span>
                <span className="text-xs leading-5 text-muted-foreground">{c.detail || label(c.excluded)}</span>
              </div><Needs candidate={c} /></li>
            ))}
          </ul>
        </div>
      )}
      {decision.notes?.map((n) => <p key={n} className="text-xs text-muted-foreground">{n}</p>)}
    </div>
  );
}

const DOT = { ok: "bg-success", warn: "bg-warning", error: "bg-destructive" } as const;

export function Timeline({ steps }: { steps: TimelineStep[] }) {
  return (
    <ol className="text-sm">
      {steps.map((s, i) => (
        <li key={i} className="flex gap-3">
          <span className="w-16 shrink-0 pt-px text-right font-mono text-xs leading-5 text-muted-foreground tabular-nums">{s.t.toFixed(1)}</span>
          <span className="relative flex w-2 shrink-0 justify-center" aria-hidden>
            {i < steps.length - 1 && <span className="absolute top-2 h-full w-px bg-border" />}
            <span className={cn("relative mt-1.5 size-2 rounded-full", DOT[s.status])} />
          </span>
          <span className="pb-3 leading-5">{s.message}<span className="sr-only"> ({s.status})</span></span>
        </li>
      ))}
    </ol>
  );
}

/** The endpoint that was called and, where they differ, the provider's API behind it. */
export function endpointText(params: Record<string, unknown>): string {
  const names: Record<string, string> = { responses: "Responses", embeddings: "Embeddings", messages: "Messages" };
  const apis: Record<string, string> = { responses: "the Responses API", messages: "the Messages API" };
  const called = names[String(params.endpoint)] ?? "Chat Completions";
  if (!params.upstream_api) return called;
  if (params.upstream_api === params.endpoint) return `${called}, not translated`;
  return `${called}, translated to ${apis[String(params.upstream_api)] ?? "the provider's chat format"}`;
}

function contentMessages(content: NonNullable<RequestDetail["content"]>): ContentMessage[] {
  if (content.input) return content.input.map((text) => ({ role: "input", content: text }));
  return [...(content.messages ?? []), { role: "assistant", content: content.completion ?? "", tool_calls: content.tool_calls }];
}

export function RequestDetailView({ path }: { path: string }) {
  const query = useTeamQuery<RequestDetail>(path);
  const config = useConfig();
  const [tab, setTab] = useState("summary");
  return (
    <Loaded query={query}>
      {(r) => (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-2">
            <StatusBadge status={r.status} />
            {r.simulated && <SimulatedBadge />}
            {r.fallback_count > 0 && <StatusBadge status="info" text={`${r.fallback_count} fallback${r.fallback_count > 1 ? "s" : ""}`} />}
            <span className="text-xs text-muted-foreground">{dateTime(r.created_at)}</span>
          </div>
          {r.error_message && (
            <div className="rounded-md border border-destructive/30 bg-destructive/5 p-3 text-sm">
              <p className="font-mono text-xs text-destructive">{r.error_code}</p>
              <p className="mt-1">{r.error_message}</p>
            </div>
          )}
          <Tabs value={tab} onValueChange={setTab}>
            <TabsList><TabsTrigger value="summary">Summary</TabsTrigger><TabsTrigger value="routing">Routing</TabsTrigger><TabsTrigger value="timeline">Timeline</TabsTrigger><TabsTrigger value="cost">Cost</TabsTrigger></TabsList>
            <TabsContent value="summary" className="space-y-5 pt-3">
              {r.attempts.length > 0 && <Waterfall total={r.latency_ms ?? 0} overhead={r.overhead_ms} attempts={r.attempts} />}
              <Definition items={[
                ["Endpoint", endpointText(r.params)],
                ["Requested model", <span key="m" className="font-mono text-[13px]">{r.requested_model}</span>],
                ["Answered by", r.provider ? <span key="p" className="font-mono text-[13px]">{r.provider}/{r.model}</span> : "–"],
                ["Latency", duration(r.latency_ms)],
                ["Time to first token", r.stream ? duration(r.ttft_ms) : "Not streamed"],
                ["Tokens", `${count(r.input_tokens)} in, ${count(r.output_tokens)} out`],
                ...(r.params.reasoning_tokens ? [["Reasoning", `${count(Number(r.params.reasoning_tokens))} of the output tokens`] as [string, string]] : []),
                ...(r.params.image_count ? [["Images", `${String(r.params.image_count)}, ${size(Number(r.params.image_bytes))} in all. Not stored`] as [string, string]] : []),
                ["Cost", `${money(r.cost_micro)} (${label(r.cost_status).toLowerCase()})`],
                ["Cache", label(r.cache_status)],
                ...(r.semantic_cache ? [["Semantic cache", semanticText(r.semantic_cache)] as [string, string]] : []),
                ["Source", r.api_key_name ? `${label(r.source)}: ${r.api_key_name}` : label(r.source)],
                ...(r.session_id ? [["Session", <Link key="s" href={`/app/sessions?id=${encodeURIComponent(r.session_id)}`} className="font-mono text-xs break-all text-primary hover:underline">{r.session_id}</Link>] as [string, React.ReactNode]] : []),
                ...(r.prompt ? [["Prompt", <Link key="pr" href={`/app/prompts?id=${r.prompt.id}`} className="text-primary hover:underline">{r.prompt.name}, version {r.prompt.version}{r.prompt.label && ` (${r.prompt.label})`}</Link>] as [string, React.ReactNode]] : []),
                ...(r.project ? [["Project", r.project] as [string, string]] : []),
                ...(r.end_user ? [["End user", <span key="u" className="font-mono text-xs">{r.end_user}</span>] as [string, React.ReactNode]] : []),
                ...(r.guardrails.length ? [["Guardrails", r.guardrails.map((g) => `${g.rule}: ${label(g.outcome).toLowerCase()} (${g.stage === "input" ? "request" : "answer"})`).join(", ")] as [string, string]] : []),
                ["HTTP status", r.http_status ?? "–"],
                ["Finish reason", label(r.finish_reason)],
              ]} />
              <div className="space-y-1.5 border-t pt-4 text-sm">
                <p className="flex items-center justify-between gap-2"><span className="text-muted-foreground">Request ID</span><span className="flex min-w-0 items-center gap-1"><code className="truncate text-xs">{r.id}</code><CopyButton text={r.id} label="Copy request ID" /></span></p>
                {r.trace_id && (
                  <p className="flex items-center justify-between gap-2">
                    <span className="text-muted-foreground">Trace ID</span>
                    <span className="flex min-w-0 items-center gap-1"><code className="truncate text-xs">{r.trace_id}</code><CopyButton text={r.trace_id} label="Copy trace ID" /></span>
                  </p>
                )}
                {r.trace_id && config.data?.trace_ui_url && <a href={`${config.data.trace_ui_url}/trace/${r.trace_id}`} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-primary hover:underline">Open trace <ExternalLink className="size-3.5" aria-hidden /></a>}
              </div>
              <details className="text-sm">
                <summary className="cursor-pointer text-muted-foreground">Request parameters</summary>
                <Definition className="mt-3" items={Object.entries(r.params).filter(([k]) => k !== "routing").map(([k, v]) => [label(k), v == null ? "–" : String(v)])} />
              </details>
              {r.content ? (
                <div className="space-y-2 border-t pt-4">
                  <p className="text-sm font-medium">Content</p>
                  {contentMessages(r.content).map((m, i) => (
                    <div key={i} className="space-y-2 rounded-md border p-3 text-sm"><p className="text-xs text-muted-foreground">{label(m.role)}</p>{m.content && <p className="break-words whitespace-pre-wrap">{m.content}</p>}{m.tool_calls && <ToolCalls calls={m.tool_calls} />}</div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">{r.content_logged ? "Your role cannot view logged content." : "Prompts and answers were not stored."}</p>
              )}
            </TabsContent>
            <TabsContent value="routing" className="pt-3"><DecisionTable decision={r.routing} /></TabsContent>
            <TabsContent value="timeline" className="pt-3"><p className="mb-3 text-xs text-muted-foreground">Milliseconds since Relay received the request.</p><Timeline steps={r.timeline} /></TabsContent>
            <TabsContent value="cost" className="space-y-3 pt-3">
              {r.ledger.length === 0 ? <p className="text-sm text-muted-foreground">Nothing was charged.{r.saved_micro > 0 && ` The cache saved an estimated ${money(r.saved_micro)}.`}</p> : r.ledger.map((l) => (
                <div key={l.attempt_no} className="rounded-md border p-3">
                  <p className="mb-2 flex items-center justify-between text-sm"><span className="font-mono text-[13px]">{l.provider}/{l.model}{l.attempt_no === 0 && <span className="font-sans text-muted-foreground"> to look in the semantic cache</span>}</span><StatusBadge status={l.cost_status} /></p>
                  <Definition items={[["Reserved before the call", money(l.estimated_micro)], ["Charged", money(l.cost_micro)], ["Tokens", `${count(l.input_tokens)} in, ${count(l.output_tokens)} out`], ...(l.cached_input_tokens ? [["Read from the provider's cache", `${count(l.cached_input_tokens)} tokens`] as [string, string]] : []), ["Price version", l.price_version], ...(l.reported_micro != null ? [["Cost source", "Reported by the provider"] as [string, string]] : [])]} />
                </div>
              ))}
              <Link href="/docs#costs" className="text-xs text-primary hover:underline">How costs are calculated</Link>
            </TabsContent>
          </Tabs>
        </div>
      )}
    </Loaded>
  );
}
