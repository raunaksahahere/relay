"use client";

import Link from "next/link";
import { useState } from "react";

import { providerColor } from "@/components/charts";
import { Badge, Card, CardHeader, Loaded, Select } from "@/components/common";
import { useTeamQuery } from "@/hooks/use-session";
import { count, duration, label, money, percent, plural } from "@/lib/format";

export const WORKLOADS = { chat: "Plain chat", streamed: "Streamed chat", tools: "Tool calls", structured: "Structured output", embeddings: "Embeddings" } as const;
type Workload = keyof typeof WORKLOADS;

interface Row {
  provider: string; model?: string; name: string; requests: number; attempts: number; succeeded: number; failed: number;
  rate_limited: number; fallbacks: number; p50_ms: number | null; p95_ms: number | null; ttft_ms: number | null;
  tokens_per_second: number | null; speed_samples: number; input_tokens: number; output_tokens: number;
  cost_micro: number; average_cost_micro: number | null; success_rate: number | null; enough: boolean;
  workloads: Partial<Record<Workload, number>>; circuit_opened: number; enabled_models: number | null; unavailable_models: number | null;
}
interface Result { enough: number; rows: Row[]; seen: { provider: string; model: string }[] }

const HEAD = ["Deployment", "Requests", "Success", "P50 / P95", "First token", "Tokens / s", "Tokens in / out", "Cost", "As fallback", "Rate limited", "Circuit opened"];

/** Deployments side by side. Sorted by traffic and never ranked: the workloads behind them differ. */
export function Deployments({ range }: { range: string }) {
  const [provider, setProvider] = useState("");
  const [model, setModel] = useState("");
  const [workload, setWorkload] = useState("");
  const [by, setBy] = useState("deployment");
  const query = new URLSearchParams(range);
  for (const [key, value] of Object.entries({ provider, model, workload, by })) if (value) query.set(key, value);
  const result = useTeamQuery<Result>(`/analytics/deployments?${query}`, { placeholderData: (old) => old });
  const seen = result.data?.seen ?? [];
  const slugs = [...new Set(seen.map((s) => s.provider))];
  const models = [...new Set(seen.filter((s) => !provider || s.provider === provider).map((s) => s.model))];
  const pick = (name: string, value: string, set: (v: string) => void, options: [string, string][], all: string) => (
    <Select aria-label={name} className="h-8 max-w-44" value={value} onChange={(e) => set(e.target.value)}><option value="">{all}</option>{options.map(([v, text]) => <option key={v} value={v}>{text}</option>)}</Select>
  );
  return (
    <Card>
      <CardHeader title="Deployments compared" hint="From recorded attempts and the charges made for them. Compare within one workload: a long tool call says nothing about short chats." />
      <div className="flex flex-wrap gap-2 border-b px-4 pb-3">
        {pick("Deployment", provider, (v) => { setProvider(v); setModel(""); }, slugs.map((s) => [s, s]), "All deployments")}
        {pick("Model", model, setModel, models.map((m) => [m, m]), "All models")}
        {pick("Workload", workload, setWorkload, Object.entries(WORKLOADS), "All workloads")}
        <Select aria-label="One row for each" className="h-8" value={by} onChange={(e) => setBy(e.target.value)}><option value="deployment">By deployment</option><option value="model">By model</option></Select>
      </div>
      <Loaded query={result}>{(d) => d.rows.length === 0 ? <p className="p-4 text-sm text-muted-foreground">No provider was called with these filters.</p> : (
        <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Deployments compared">
          <table className="w-full text-sm whitespace-nowrap">
            <thead><tr className="border-b text-left text-xs text-muted-foreground">{HEAD.map((h, i) => <th key={h} scope="col" className={`px-3 py-2 font-medium ${i ? "text-right" : ""}`}>{h}</th>)}</tr></thead>
            <tbody className="divide-y tabular-nums">{d.rows.map((r) => (
              <tr key={`${r.provider}/${r.model ?? ""}`} className="[&>td]:px-3 [&>td]:py-2.5 [&>td]:text-right">
                <th scope="row" className="px-3 py-2.5 text-left font-normal">
                  <span className="flex items-center gap-2"><span className="size-2 shrink-0 rounded-[2px]" style={{ background: providerColor(r.provider) }} aria-hidden /><Link href={`/app/providers/${r.provider}`} className="font-medium hover:underline">{r.provider}</Link>{!r.enough && <Badge tone="warn">Few samples</Badge>}</span>
                  {r.model && <span className="block pl-4 font-mono text-xs">{r.model}</span>}
                  <span className="block pl-4 text-xs text-muted-foreground">{Object.entries(r.workloads).map(([k, n]) => `${WORKLOADS[k as Workload].toLowerCase()} ${count(n)}`).join(", ")}</span>
                  {!!r.unavailable_models && <span className="block pl-4 text-xs text-warning">{plural(r.unavailable_models, "enabled model")} no longer listed</span>}
                </th>
                <td>{count(r.requests)}<span className="block text-xs text-muted-foreground">{plural(r.attempts, "attempt")}</span></td>
                <td>{percent(r.success_rate)}<span className="block text-xs text-muted-foreground">{count(r.failed)} failed</span></td>
                <td>{duration(r.p50_ms)} / {duration(r.p95_ms)}</td>
                <td>{duration(r.ttft_ms)}</td>
                <td>{r.tokens_per_second == null ? "–" : <>{r.tokens_per_second.toFixed(0)}<span className="block text-xs text-muted-foreground">{plural(r.speed_samples, "stream")}</span></>}</td>
                <td>{count(r.input_tokens)} / {count(r.output_tokens)}</td>
                <td>{money(r.cost_micro)}<span className="block text-xs text-muted-foreground">{money(r.average_cost_micro)} per answer</span></td>
                <td>{count(r.fallbacks)}</td>
                <td>{count(r.rate_limited)}</td>
                <td>{count(r.circuit_opened)}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}</Loaded>
      <p className="border-t px-4 py-3 text-xs text-muted-foreground">Latencies are of successful attempts. Tokens per second is the median over streamed answers of at least 10 tokens, after the first token. {`Fewer than ${result.data?.enough ?? 30} answers are marked, as their rates and percentiles can change a lot.`} {workload && `Showing ${label(workload).toLowerCase()} only; circuits are counted for the whole deployment.`}</p>
    </Card>
  );
}
