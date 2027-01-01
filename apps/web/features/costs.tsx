"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import { ArrowRight, Download } from "lucide-react";
import Link from "next/link";
import { type ReactNode, useEffect, useState } from "react";

import { series, TimeChart } from "@/components/charts";
import { Badge, Card, CardHeader, Definition, ErrorState, Loaded, Rows, Select, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { useTeam, useTeamQuery } from "@/hooks/use-session";
import { api } from "@/lib/api";
import { count, date, dateTime, label, money, percent, plural } from "@/lib/format";
import { cn } from "@/lib/utils";

interface Totals {
  charges: number; charged_requests: number; cost_micro: number; metered_micro: number; estimated_micro: number;
  unknown_micro: number; unknown_charges: number; repeated_micro: number; repeated_charges: number;
  failed_micro: number; failed_charges: number; unattributable_micro: number; requests: number | null;
  saved_by_exact_cache_micro: number | null; cache_hits: number | null;
}
interface Summary {
  window: { start: string; end: string }; current: Totals; previous: Totals; held_micro: number | null;
  imported: { records: number; cost_micro: number; without_cost: number };
}
export interface CostRow {
  value: string | null; state: "value" | "none" | "unavailable"; label: string | null; cost_micro: number; previous_micro: number;
  share: number | null; requests: number; charges: number; unconfirmed_micro: number;
}
interface CostBreakdown { rows: CostRow[]; total_micro: number; rest: { values: number; cost_micro: number } }
export type Parts = Record<"volume" | "models" | "input" | "output" | "prices" | "repeats" | "other", number>;
interface Change { previous_micro: number; current_micro: number; change_micro: number; parts: Parts | null; models_without_price: string[] }
type NoForecast = "no_spending" | "few_days" | "few_active_days" | "sparse" | "unknown_charges" | "recent_change" | "recent_spike" | "irregular";
interface Month {
  state: "estimate" | "insufficient_history"; spent_micro: number; complete_days: number; least_days: number;
  expected_micro?: number; low_micro?: number; high_micro?: number; range_basis?: "past_errors" | "recent_days";
  method?: "last_week" | "same_weekday"; backtest?: { trials: number; days_ahead: number; error: number | null; bias: number | null; total_error: number | null; miss_micro: number | null };
  reason?: NoForecast; message?: string;
}
interface Threshold { percent: number; micro: number; state: "reached" | "expected" | "not_in_this_period" | "insufficient_history"; at: string | null }
interface Forecast {
  history: { first_day: string | null; days: number; active_days: number; total_micro: number; largest_day_micro: number; unknown_micro: number; estimated_micro: number };
  as_of: string; days: { day: string; cost_micro: number; complete: boolean }[]; daily_micro: number | null; month: Month;
  budgets: { id: string; name: string; period: string; end_user: string | null; limit_micro: number; spent_micro: number; reserved_micro: number; thresholds: Threshold[] }[];
  anomalies: { state: "ok" | "insufficient_history"; least_days: number; days: { day: string; cost_micro: number; typical_micro: number; limit_micro: number; complete: boolean }[] };
}
interface Recommendation {
  rank: number; kind: "failed_attempts" | "cheaper_model" | "exact_cache" | "semantic_cache" | "semantic_cache_off"; scope: { alias?: string; provider?: string; model?: string };
  alternative: string | null; requests: number; benefit_micro: number | null; basis: "observed" | "modeled" | "unknown"; enough: boolean;
  evidence: Record<string, string>; simulate: { alias: string; strategy: string } | null; notes: string[]; overlaps_with: number[];
}
interface Entry {
  id: string; created_at: string; request_id: string; in_log: boolean; request_status: string | null; attempt_no: number;
  attempt_status: string | null; error_class: string | null; provider: string; model: string; api_key_name: string | null;
  input_tokens: number; output_tokens: number; cost_micro: number; cost_status: string;
}

const DIMENSIONS: [string, string][] = [
  ["model", "Model"], ["provider", "Deployment"], ["api_key", "API key"], ["project", "Project"], ["end_user", "End user"],
  ["workload", "Workload"], ["endpoint", "Endpoint"], ["prompt", "Prompt version"], ["session", "Session"], ["source", "Source"], ["status", "Certainty"],
];
const PARTS: [keyof Parts, string, string][] = [
  ["volume", "Number of requests", "At the average cost of a request before"],
  ["models", "Choice of models", "Including models used in only one of the periods"],
  ["input", "Input per request", "Longer or shorter prompts"],
  ["output", "Output per request", "Longer or shorter answers"],
  ["prices", "Prices", "The same tokens at another price"],
  ["repeats", "Retries and fallbacks", "Attempts after the first"],
  ["other", "Everything else", "Cache writes, long prompts, estimates and rounding"],
];
const NOTES: Record<string, string> = {
  most_it_can_save: "At most: some failures cannot be avoided",
  same_tokens_assumed: "Assumes the same number of tokens",
  experimental: "Experimental, and a match can be wrong: compare the matches with the fresh answers in the request logs before serving any",
  quality_not_compared: "Answers may be worse: quality was not compared",
  eligibility_unchecked: "Not checked whether every request can use it; a simulation does",
  repeats_unknown: "Relay keeps no prompts, so it cannot know how many were the same",
  observe_mode: "Measured in observe mode: nothing was served from the cache",
  lookups_subtracted: "After what all lookups cost",
  lookups_cost_more: "All lookups together cost more than the answers they matched. Turning it off saves this",
};
const QUESTION: Record<Recommendation["kind"], (r: Recommendation) => string> = {
  failed_attempts: (r) => `Failed attempts at ${r.scope.model} were charged`,
  cheaper_model: (r) => `${r.scope.alias} could use ${r.alternative} instead of ${r.scope.model}`,
  exact_cache: () => "Turn on the exact cache for requests with temperature 0",
  semantic_cache: (r) => `Review what the semantic cache matched for ${r.scope.alias}: serving it could save money`,
  semantic_cache_off: (r) => `Looking for similar questions to ${r.scope.alias} costs more than it finds`,
};

const signed = (micro: number) => (micro > 0 ? `+${money(micro)}` : money(micro));

/** The charges behind a number: what to ask for, and what to call it. */
export interface Evidence { title: string; query: Record<string, string> }

const evidenceOf = (by: string, row: CostRow): Evidence["query"] =>
  row.state === "value" ? { [by]: row.value! } : row.state === "none" ? { without: by } : { gone: "true" };

function Fact({ name, value, hint, onOpen }: { name: string; value: ReactNode; hint?: ReactNode; onOpen?: () => void }) {
  return (
    <div className="min-w-0 bg-card p-4">
      <p className="text-xs text-muted-foreground">{name}</p>
      <p className="mt-1 text-xl font-semibold tabular-nums">
        {onOpen ? <button type="button" onClick={onOpen} className="rounded-sm underline decoration-dotted decoration-from-font underline-offset-4 outline-none hover:decoration-solid focus-visible:ring-2 focus-visible:ring-ring">{value}<span className="sr-only">, {name}: show the charges</span></button> : value}
      </p>
      {hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}
    </div>
  );
}

function Facts({ s, open }: { s: Summary; open: (e: Evidence) => void }) {
  const c = s.current;
  const change = s.previous.cost_micro ? (c.cost_micro - s.previous.cost_micro) / s.previous.cost_micro : null;
  return (
    <Card className="overflow-hidden">
      <div className="grid gap-px bg-border sm:grid-cols-2 lg:grid-cols-4">
        <Fact name="Spent" value={money(c.cost_micro)} onOpen={() => open({ title: "All charges", query: {} })}
          hint={change == null ? "Nothing was spent in the period before" : `${change > 0 ? "+" : ""}${percent(change)} against ${money(s.previous.cost_micro)} before`} />
        <Fact name="Not confirmed" value={money(c.estimated_micro + c.unknown_micro)} onOpen={c.unknown_charges ? () => open({ title: "Charges of unknown cost", query: { status: "unknown" } }) : undefined}
          hint={`${money(c.estimated_micro)} estimated. ${money(c.unknown_micro)} unknown, counted at the most it can be`} />
        <Fact name="Failed attempts" value={money(c.failed_micro)} onOpen={c.failed_charges ? () => open({ title: "Charges for failed attempts", query: { part: "failed" } }) : undefined}
          hint={c.unattributable_micro ? `For ${money(c.unattributable_micro)} the log no longer tells` : "Part of what was spent"} />
        <Fact name="Retries and fallbacks" value={money(c.repeated_micro)} onOpen={c.repeated_charges ? () => open({ title: "Charges after a first attempt", query: { part: "repeated" } }) : undefined}
          hint="Part of what was spent. Can overlap with failed attempts" />
      </div>
      <Definition className="border-t p-4 sm:max-w-xl" items={[
        ["Held by budgets right now", s.held_micro == null ? <span key="h" className="text-muted-foreground">Unknown without a budget</span> : money(s.held_micro)],
        ["Saved by the exact cache, estimated", c.saved_by_exact_cache_micro == null ? "Unknown for this filter" : money(c.saved_by_exact_cache_micro)],
        ["Imported from other tools, not in the total", s.imported.records ? `${money(s.imported.cost_micro)}${s.imported.without_cost ? `, ${plural(s.imported.without_cost, "record")} without a cost` : ""}` : "None"],
      ]} />
    </Card>
  );
}

export function ChangeCard({ c }: { c: Change }) {
  const largest = Math.max(1, ...Object.values(c.parts ?? {}).map(Math.abs));
  return (
    <>
      <p className="px-4 text-sm">
        <span className="font-semibold tabular-nums">{signed(c.change_micro)}</span>
        <span className="text-muted-foreground"> from {money(c.previous_micro)} to {money(c.current_micro)}</span>
      </p>
      {!c.parts ? <p className="px-4 pt-2 pb-4 text-sm text-muted-foreground">{c.current_micro ? "Nothing was charged in the period before, so everything is new." : "Nothing was charged in either period."}</p> : (
        <ul className="space-y-2.5 px-4 pt-3 pb-4">
          {PARTS.map(([key, name, hint]) => {
            const value = c.parts![key];
            return (
              <li key={key} title={hint}>
                <div className="mb-1 flex justify-between gap-3 text-xs"><span>{name}</span><span className="tabular-nums">{signed(value)}</span></div>
                <div className="flex h-1.5 bg-accent" aria-hidden>
                  <div className="flex w-1/2 justify-end">{value < 0 && <div className="h-full" style={{ width: `${(-value / largest) * 100}%`, background: series(3) }} />}</div>
                  <div className="w-1/2 border-l border-muted-foreground/40">{value > 0 && <div className="h-full" style={{ width: `${(value / largest) * 100}%`, background: series(2) }} />}</div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {c.models_without_price.length > 0 && <p className="border-t px-4 py-2.5 text-xs text-muted-foreground">Prices of {c.models_without_price.join(", ")} are gone, so what they changed is under “Everything else”.</p>}
    </>
  );
}

const DUE: Record<Threshold["state"], string> = {
  reached: "Reached", expected: "", not_in_this_period: "Not in this period", insufficient_history: "Too little history",
};

const WHY_NOT: Record<NoForecast, (m: Month) => string> = {
  no_spending: () => "Nothing has been charged on a complete day yet.",
  few_days: (m) => `It needs ${m.least_days} complete days since the first charge. There ${m.complete_days === 1 ? "is" : "are"} ${m.complete_days}.`,
  few_active_days: () => "Too few of the last 28 days have charges.",
  sparse: () => "Charges come on fewer than half of the days, and not on the same weekdays.",
  unknown_charges: () => "More than a third of recent spending is from attempts whose real cost nobody knows.",
  recent_change: () => "Spending changed abruptly in the last days. A week at the new level is needed.",
  recent_spike: () => "The last week has days far above the usual, so its average says little about the next.",
  irregular: () => "Spending is too irregular: forecasts for past days were off by more than a third.",
};

export function ForecastCard({ f }: { f: Forecast }) {
  const m = f.month;
  const h = f.history;
  const odd = new Set(f.anomalies.days.map((d) => d.day));
  const points = f.days.map((d) => ({ t: Date.parse(`${d.day}T00:00:00Z`) / 1000, usual: odd.has(d.day) ? 0 : d.cost_micro, unusual: odd.has(d.day) ? d.cost_micro : 0 }));
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Card>
        <CardHeader title="Where it is going" hint="Whole days in UTC, as budgets count them. Estimates, not charges" />
        <Definition className="px-4 pb-3" items={[
          ["Spent this month", money(m.spent_micro)],
          ...(h.days > 0 ? [
            [`Spent in the last ${plural(h.days, "complete day")}`, `${money(h.total_micro)}, on ${plural(h.active_days, "day")} with charges`],
            ["Most on one of them", money(h.largest_day_micro)],
          ] as [string, ReactNode][] : []),
          ...(h.unknown_micro + h.estimated_micro > 0 ? [["Of it not confirmed by a provider", money(h.unknown_micro + h.estimated_micro)] as [string, ReactNode]] : []),
          ...(m.state === "estimate" ? [
            ["A day costs, average of the last 7", money(f.daily_micro)],
            ["Month end, estimated", <span key="m" className="font-medium">about {money(m.expected_micro)}</span>],
            ["Range", `${money(m.low_micro)} to ${money(m.high_micro)}`],
          ] as [string, ReactNode][] : []),
        ]} />
        {m.state === "insufficient_history" && <p role="status" className="px-4 pb-2 text-sm font-medium">{m.message}</p>}
        <p className="px-4 pb-4 text-xs text-muted-foreground">
          {m.state === "insufficient_history" ? WHY_NOT[m.reason ?? "irregular"](m) : <>
            {m.method === "same_weekday" ? "From the last four of each weekday." : "From the average of the last 7 days."}{" "}
            {m.range_basis === "past_errors" ? "Every forecast for a past day would have been within this range. New ones can still fall outside." : "The range is a scenario from the last week’s lower and higher days, not a probability."}{" "}
            {m.backtest?.total_error != null && `Tried on ${plural(m.backtest.trials, "past day")}, the total of ${plural(m.backtest.days_ahead, "day")} was off by ${percent(m.backtest.total_error)}, or ${money(m.backtest.miss_micro)}, on average${m.backtest.bias != null && Math.abs(m.backtest.bias) >= 0.01 ? ` and ${m.backtest.bias > 0 ? "too high" : "too low"} by ${percent(Math.abs(m.backtest.bias))}` : ""}.`}
          </>}
        </p>
        {f.budgets.length > 0 && (
          <div className="overflow-x-auto border-t" tabIndex={0} role="region" aria-label="Budget thresholds">
            <table className="w-full text-sm">
              <thead><tr className="text-left text-xs text-muted-foreground"><th className="px-4 py-2 font-medium">Budget</th><th className="px-3 py-2 font-medium">Threshold</th><th className="px-4 py-2 text-right font-medium">Expected</th></tr></thead>
              <tbody>
                {f.budgets.flatMap((b) => b.thresholds.map((t) => (
                  <tr key={`${b.id}${t.percent}`} className="border-t">
                    <td className="px-4 py-2">{b.name}{b.end_user && <span className="block font-mono text-xs text-muted-foreground">{b.end_user}</span>}</td>
                    <td className="px-3 py-2 whitespace-nowrap tabular-nums">{t.percent}% of {money(b.limit_micro)}</td>
                    <td className="px-4 py-2 text-right whitespace-nowrap tabular-nums">{t.state === "reached" ? <Badge tone="warn">Reached</Badge> : t.state === "expected" ? dateTime(t.at) : <span className="text-muted-foreground">{DUE[t.state]}</span>}</td>
                  </tr>
                )))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      <div className="flex min-w-0 flex-col gap-4">
        <TimeChart title="Spending per day" hint="The last bar is today, which is not over" data={points} kind="stack" format={money} bucket={86_400}
          series={[{ key: "usual", label: "Cost", color: series(1) }, { key: "unusual", label: "Unusual", color: "var(--destructive)" }]} />
        <Card className="flex-1">
          <CardHeader title="Unusual days" hint="Far above the median of up to 28 days before" />
          {f.anomalies.state === "insufficient_history" ? <p className="px-4 pb-4 text-sm text-muted-foreground">Needs {f.anomalies.least_days} complete days to compare with.</p>
            : f.anomalies.days.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">None in the last four weeks.</p> : (
              <ul className="divide-y border-t text-sm">
                {f.anomalies.days.map((d) => (
                  <li key={d.day} className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5">
                    <span>{date(d.day)}{!d.complete && <span className="text-muted-foreground"> (today so far)</span>}</span>
                    <span className="tabular-nums">{money(d.cost_micro)} <span className="text-muted-foreground">usually about {money(d.typical_micro)}</span></span>
                  </li>
                ))}
              </ul>
            )}
        </Card>
      </div>
    </div>
  );
}

export function Recommendations({ items, open }: { items: Recommendation[]; open: (e: Evidence) => void }) {
  if (items.length === 0) return <p className="px-4 pb-4 text-sm text-muted-foreground">Nothing worth mentioning in this period.</p>;
  return (
    <ol className="divide-y border-t">
      {items.map((r) => (
        <li key={r.rank} className="flex flex-wrap items-start gap-x-6 gap-y-2 px-4 py-3 text-sm">
          <div className="min-w-0 flex-1 basis-80">
            <p className="font-medium break-words"><span className="mr-1.5 text-muted-foreground tabular-nums">{r.rank}.</span>{QUESTION[r.kind](r)}</p>
            <p className="mt-1 text-xs text-muted-foreground">{r.notes.map((n) => NOTES[n] ?? label(n)).join(". ")}.{!r.enough && ` Only ${plural(r.requests, "request")}, too few to rely on.`}</p>
            {r.overlaps_with.length > 0 && <p className="mt-1 text-xs text-warning">Concerns some of the same charges as {r.overlaps_with.map((n) => `no. ${n}`).join(", ")}, so the amounts do not add up.</p>}
          </div>
          <div className="text-right">
            <p className="font-medium tabular-nums">{r.benefit_micro == null ? "Unknown" : `${r.basis === "observed" ? "up to" : "about"} ${money(r.benefit_micro)}`}</p>
            <p className="text-xs text-muted-foreground">{r.basis === "observed" ? "observed" : r.basis === "modeled" ? "modeled, not realized" : "no estimate"}</p>
          </div>
          <div className="flex w-full flex-wrap gap-2">
            <Button variant="outline" size="xs" onClick={() => open({ title: QUESTION[r.kind](r), query: r.evidence })}>Show {plural(r.requests, "request")}</Button>
            {r.simulate && <Button variant="outline" size="xs" asChild><Link href={`/app/routing?${new URLSearchParams({ simulate: r.simulate.alias, strategy: r.simulate.strategy })}`}>Simulate <ArrowRight /></Link></Button>}
          </div>
        </li>
      ))}
    </ol>
  );
}

const ENTRIES: ColumnDef<Entry, unknown>[] = [
  { id: "at", header: "Time", enableSorting: false, cell: ({ row }) => <span className="text-muted-foreground tabular-nums">{dateTime(row.original.created_at)}</span> },
  { id: "model", header: "Model", enableSorting: false, cell: ({ row: { original: e } }) => <span className="font-mono text-xs">{e.provider}/{e.model}{e.attempt_no > 1 && <span className="text-muted-foreground"> attempt {e.attempt_no}</span>}</span> },
  { id: "cost", header: "Cost", enableSorting: false, meta: { align: "right" }, cell: ({ row: { original: e } }) => <span>{money(e.cost_micro)}{e.cost_status !== "metered" && <span className="ml-1 text-warning">{e.cost_status}</span>}</span> },
  { id: "tokens", header: "Tokens", enableSorting: false, meta: { align: "right" }, cell: ({ row: { original: e } }) => `${count(e.input_tokens)} in, ${count(e.output_tokens)} out` },
  { id: "status", header: "Attempt", enableSorting: false, cell: ({ row: { original: e } }) => e.attempt_status ? <StatusBadge status={e.attempt_status} /> : <span className="text-muted-foreground">Unavailable</span> },
  { id: "open", header: "Request", enableSorting: false, cell: ({ row: { original: e } }) => e.in_log ? <Link className="text-xs text-primary hover:underline" href={`/app/requests?id=${e.request_id}`}>Inspect</Link> : <span className="text-xs text-muted-foreground">No longer in the log</span> },
];

function EvidenceSheet({ evidence, range, onClose }: { evidence: Evidence | null; range: string; onClose: () => void }) {
  const { team } = useTeam();
  const path = `/teams/${team.id}/costs`;
  const query = new URLSearchParams([...new URLSearchParams(range), ...Object.entries(evidence?.query ?? {})]).toString();
  const found = useInfiniteQuery({
    queryKey: ["team", team.id, "cost-entries", query],
    enabled: !!evidence,
    initialPageParam: "",
    queryFn: ({ pageParam, signal }) => api<{ items: Entry[]; next_cursor: string | null }>(`${path}/entries?${query}${pageParam && `&cursor=${encodeURIComponent(pageParam)}`}`, { signal }),
    getNextPageParam: (page) => page.next_cursor,
  });
  const items = found.data?.pages.flatMap((p) => p.items);
  return (
    <Sheet open={!!evidence} onOpenChange={(on) => !on && onClose()}>
      <SheetContent className="w-full overflow-y-auto sm:max-w-3xl">
        <SheetHeader>
          <SheetTitle className="pr-8 break-words">{evidence?.title}</SheetTitle>
          <SheetDescription>Every charge in the ledger that this number consists of, newest first.</SheetDescription>
        </SheetHeader>
        <div className="px-4"><Button variant="outline" size="sm" asChild><a href={`/api${path}/entries.csv?${query}`} download><Download /> CSV</a></Button></div>
        {found.error && !items ? <ErrorState error={found.error} retry={() => found.refetch()} /> : !items ? <Rows /> : (
          <DataTable columns={ENTRIES} rows={items} rowId={(e) => e.id} empty={<p className="p-4 text-sm text-muted-foreground">No charges in this period.</p>} />
        )}
        {found.hasNextPage && <div className="p-4"><Button variant="outline" size="sm" disabled={found.isFetchingNextPage} onClick={() => found.fetchNextPage()}>Show more</Button></div>}
      </SheetContent>
    </Sheet>
  );
}

const rowName = (r: CostRow) => (r.state === "none" ? "Not given" : r.state === "unavailable" ? "No longer in the log" : r.label);

/** The period is fixed and a report can be slow, so returning to the tab does not ask again. */
const ONCE = { staleTime: Infinity };

export function Waiting() {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), 4000);
    return () => clearTimeout(timer);
  }, []);
  return <><Rows />{slow && <p role="status" className="px-4 pb-4 text-sm text-muted-foreground">Still reading every request of this period. With hundreds of thousands this takes up to a minute; a shorter period is faster.</p>}</>;
}

function BreakdownCard({ range, open }: { range: string; open: (e: Evidence) => void }) {
  const [by, setBy] = useState("model");
  const found = useTeamQuery<CostBreakdown>(`/costs/breakdown?${range}&by=${by}`, ONCE);
  const name = DIMENSIONS.find(([k]) => k === by)![1];
  const columns: ColumnDef<CostRow, unknown>[] = [
    { id: "name", header: name, enableSorting: false, cell: ({ row: { original: r } }) => <button type="button" disabled={!r.charges} aria-label={`Charges of ${rowName(r)}`} onClick={() => open({ title: `${name}: ${rowName(r)}`, query: evidenceOf(by, r) })} className={cn("block max-w-80 truncate rounded-sm text-left underline decoration-dotted decoration-from-font underline-offset-4 outline-none enabled:hover:decoration-solid focus-visible:ring-2 focus-visible:ring-ring disabled:no-underline", r.state !== "value" && "text-muted-foreground italic")}>{by === "status" || by === "workload" || by === "source" ? label(rowName(r)) : rowName(r)}</button> },
    { accessorKey: "cost_micro", header: "Cost", meta: { align: "right" }, cell: ({ row }) => money(row.original.cost_micro) },
    { id: "share", header: "Share", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => percent(row.original.share) },
    { accessorKey: "previous_micro", header: "Before", meta: { align: "right" }, cell: ({ row }) => <span className="text-muted-foreground">{money(row.original.previous_micro)}</span> },
    { accessorKey: "requests", header: "Requests", meta: { align: "right" }, cell: ({ row }) => count(row.original.requests) },
    { accessorKey: "unconfirmed_micro", header: "Not confirmed", meta: { align: "right" }, cell: ({ row }) => money(row.original.unconfirmed_micro) },
  ];
  return (
    <Card>
      <CardHeader title="What it was spent on" hint="Rows always add up to the total. Open one to see its charges"
        actions={<Select aria-label="Group by" value={by} onChange={(e) => setBy(e.target.value)}>{DIMENSIONS.map(([k, n]) => <option key={k} value={k}>{n}</option>)}</Select>} />
      <Loaded query={found} skeleton={<Waiting />}>{(d) => <>
        <DataTable columns={columns} rows={d.rows} rowId={(r) => `${r.state}${r.value}`} empty={<p className="px-4 pb-4 text-sm text-muted-foreground">Nothing was charged in this period.</p>} />
        {d.rest.values > 0 && <p className="border-t px-4 py-2.5 text-xs text-muted-foreground">{count(d.rest.values)} more, {money(d.rest.cost_micro)} together</p>}
      </>}</Loaded>
    </Card>
  );
}

const LENGTH: Record<string, number> = { "15m": 0.25, "1h": 1, "24h": 24, "7d": 168, "30d": 720 };

/** One period for the whole view, so that every number and its charges are about the same moments. */
export function fixed(range: string, now = Date.now()): string {
  const hours = LENGTH[new URLSearchParams(range).get("range") ?? ""];
  if (!hours) return range;
  return new URLSearchParams({ range: "custom", start: new Date(now - hours * 3_600_000).toISOString(), end: new Date(now).toISOString() }).toString();
}

/** Needs `key={range}`: another range is another view. */
export function Costs({ range }: { range: string }) {
  const [evidence, open] = useState<Evidence | null>(null);
  const [q] = useState(() => fixed(range));
  const summary = useTeamQuery<Summary>(`/costs?${q}`, ONCE);
  const change = useTeamQuery<Change>(`/costs/change?${q}`, ONCE);
  const forecast = useTeamQuery<Forecast>("/costs/forecast", ONCE);
  const ideas = useTeamQuery<{ items: Recommendation[] }>(`/costs/recommendations?${q}`, ONCE);
  return (
    <div className="space-y-4">
      <Loaded query={summary} skeleton={<Waiting />}>{(s) => <>
        <Facts s={s} open={open} />
        <p className="text-xs text-muted-foreground">Calculated {dateTime(new Date(summary.dataUpdatedAt).toISOString())}. Reload the page to include newer charges.</p>
      </>}</Loaded>
      <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
        <BreakdownCard range={q} open={open} />
        <Card>
          <CardHeader title="Why it changed" hint="Against the period before. The parts add up exactly" />
          <Loaded query={change}>{(c) => <ChangeCard c={c} />}</Loaded>
        </Card>
      </div>
      <Loaded query={forecast}>{(f) => <ForecastCard f={f} />}</Loaded>
      <Card>
        <CardHeader title="What could be done" hint="Those with enough evidence first, then by amount. Nothing is changed for you, and the amounts are not added up" />
        <Loaded query={ideas}>{(d) => <Recommendations items={d.items} open={open} />}</Loaded>
      </Card>
      <EvidenceSheet evidence={evidence} range={q} onClose={() => open(null)} />
    </div>
  );
}
