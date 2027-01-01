"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import type { ColumnDef } from "@tanstack/react-table";
import { ArrowRight, Download, FlaskConical, Plus, Trash2, X } from "lucide-react";
import Link from "next/link";
import { type ReactNode, useState } from "react";

import { Badge, Card, CardHeader, Confirm, Definition, EmptyState, ErrorState, Field, Loaded, Meter, Rows, Select, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { api } from "@/lib/api";
import { ago, count, date, dateTime, duration, label, money, percent, plural } from "@/lib/format";
import type { Policy, Provider, Strategy } from "@/types/api";

type Draft = Omit<Policy, "id" | "updated_at">;
type Status = "queued" | "running" | "completed" | "cancelled" | "stopped";
interface Head {
  id: string; name: string; status: Status; stop_reason: string | null; alias: string; seed: string; window_start: string; window_end: string;
  population: number; sampled: number; created_at: string; expires_at: string;
}
interface Listed extends Head { created_by: string | null; strategy: string; delta_micro: number | null; delta_share: number | null; lost: number | null }
interface Side {
  routable: number; choices: { model: string; requests: number; share: number }[]; top_deployment: { deployment: string; share: number } | null;
  with_fallback: number; fallback_share: number | null; missing_price_share: number | null;
  exclusions: { model: string; code: string; requests: number; capability: boolean }[];
}
interface BudgetEnd { reached_at: string | null; refused: number; refused_share: number | null }
export interface Report {
  cohort: { population: number; sampled: number; replayed: number; excluded: { reason: string; requests: number }[]; coverage: number | null };
  confidence: "insufficient" | "low" | "normal"; unknown: { fact: string; requests: number }[];
  observed: { cost_micro: number; successful: number; fallbacks: number };
  agreement: { compared: number; same: number; share: number | null } | null;
  routable: { both: number; only_baseline: number; only_candidate: number; neither: number };
  lost: { requests: number; share: number | null; observed_micro: number; reasons: { code: string; requests: number; capability: boolean }[] };
  cost: {
    matched: number; without_tokens: number; bounded: number; baseline_micro: number | null; candidate_micro: number | null; delta_micro: number | null;
    delta_share: number | null; window_delta_micro: number | null; window_interval_micro: [number, number] | null;
  };
  sensitivity: { output_percent: number; baseline_micro: number; candidate_micro: number; delta_micro: number; delta_share: number | null }[] | null;
  changed: { requests: number; share: number | null; moves: { from: string | null; to: string | null; requests: number; delta_micro: number | null }[] };
  baseline: Side; candidate: Side; latency: { requests: number; baseline_ms: number; candidate_ms: number } | null;
  budget: { limit_micro: number; baseline: BudgetEnd; candidate: BudgetEnd } | null; assumptions: string[];
}
interface Detail extends Head { done: number; baseline: Draft; candidate: Draft; models: Record<string, string>; scenario: { signals: string }; report: Report | null }
interface Choice { ranked: string[]; excluded: Record<string, [string, string]>; fallbacks: number; cost_micro: number | null }
interface Replayed {
  position: number; request_id: string; requested_at: string; excluded: string | null; changed: boolean | null; unknown: string[] | null;
  observed: { served: string | null; status: string; cost_micro: number } | null; baseline: Choice | null; candidate: Choice | null;
}
type Show = "all" | "changed" | "lost" | "excluded";

const LEFT_OUT: Record<string, string> = {
  answered_from_cache: "Answered from the cache, so nothing was routed", refused_before_routing: "Refused before routing, by a limit, budget or guardrail",
  size_not_recorded: "The size was not recorded", bound_to_one_model: "Continues encrypted reasoning, which only one model can read",
  image_sizes_not_recorded: "Has images whose sizes were not recorded", no_longer_in_the_log: "No longer in the log",
  key_no_longer_valid: "The API key is no longer valid", not_permitted_now: "The API key may no longer use this alias",
};
const STOPPED: Record<string, string> = {
  configuration_changed: "The configuration changed while it ran, so its numbers would describe neither state. Start it again.",
  author_lost_access: "Whoever started it may no longer run simulations.",
};
const STRATEGIES: Strategy[] = ["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"];
const signed = (micro: number | null) => (micro != null && micro > 0 ? `+${money(micro)}` : money(micro));
const over = (s: Head) => s.status !== "queued" && s.status !== "running";

/** What to try, and on which requests. `start` is a draft from the editor, or a saved policy. */
export function SimulationForm({ start, policies, providers, onStarted, onCancel }: { start: Draft; policies: Policy[]; providers: Provider[]; onStarted: (id: string) => void; onCancel: () => void }) {
  const [strategy, setStrategy] = useState(start.strategy);
  const [alias, setAlias] = useState(policies.some((p) => p.alias === start.alias) ? start.alias : (policies[0]?.alias ?? ""));
  const [days, setDays] = useState(7);
  const [sample, setSample] = useState(1000);
  const [seed, setSeed] = useState("relay");
  const [signals, setSignals] = useState("recorded");
  const [outages, setOutages] = useState<string[]>([]);
  const [prices, setPrices] = useState<Record<string, number>>({});
  const [budget, setBudget] = useState("");
  const [output, setOutput] = useState("20");
  const refs = providers.flatMap((p) => p.models.map((m) => ({ id: m.id, ref: `${p.slug}/${m.upstream_id}` })));
  const run = useTeamMutation<void, { id: string }>({
    path: "/simulations", refresh: ["/simulations"],
    body: () => ({ candidate: { ...start, strategy }, alias, days, sample, seed, scenario: { signals, outages, price_percent: prices, budget_usd: budget || null, output_percent: output ? Number(output) : null } }),
  });
  return (
    <Card>
      <CardHeader title="New simulation" hint="Replays past requests with the policy as it is saved now and with the one below, and compares the decisions. No model is called, and no policy changes." />
      <form className="space-y-5 px-4 pb-4" onSubmit={(e) => { e.preventDefault(); run.mutate(undefined, { onSuccess: ({ id }) => onStarted(id) }); }}>
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="Strategy to try" hint={`${plural(start.rules.length, "model")} of ${start.alias}`}>{(p) => <Select {...p} className="w-full" value={strategy} onChange={(e) => setStrategy(e.target.value as Strategy)}>{STRATEGIES.map((s) => <option key={s} value={s}>{label(s)}</option>)}</Select>}</Field>
          <Field label="Requests sent to">{(p) => <Select {...p} className="w-full" value={alias} onChange={(e) => setAlias(e.target.value)}>{policies.map((x) => <option key={x.id} value={x.alias}>{x.alias}</option>)}</Select>}</Field>
          <Field label="In the last days">{(p) => <Input {...p} type="number" min={1} max={90} required value={days} onChange={(e) => setDays(Number(e.target.value))} />}</Field>
          <Field label="At most" hint="More are sampled at random">{(p) => <Input {...p} type="number" min={1} max={5000} required value={sample} onChange={(e) => setSample(Number(e.target.value))} />}</Field>
        </div>
        <details className="rounded-md border px-3 py-2">
          <summary className="cursor-pointer text-sm font-medium outline-none focus-visible:ring-2 focus-visible:ring-ring">What if</summary>
          <div className="mt-4 space-y-4 pb-2">
            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              <Field label="Health and latency" hint={signals === "recorded" ? "As each request saw them" : signals === "current" ? "As they are now, for all requests" : "All models healthy and equally fast"}>{(p) => <Select {...p} className="w-full" value={signals} onChange={(e) => setSignals(e.target.value)}><option value="recorded">Recorded</option><option value="current">Of this moment</option><option value="neutral">Ignored</option></Select>}</Field>
              <Field label="Budget (USD)" hint="Would it be reached in this time?">{(p) => <Input {...p} type="number" min={0.000001} step="any" value={budget} onChange={(e) => setBudget(e.target.value)} />}</Field>
              <Field label="Answers of other models (± %)" hint="Cost if they write that much less or more">{(p) => <Input {...p} type="number" min={1} max={100} value={output} onChange={(e) => setOutput(e.target.value)} />}</Field>
              <Field label="Seed" hint="The same seed gives the same result">{(p) => <Input {...p} required maxLength={40} value={seed} onChange={(e) => setSeed(e.target.value)} />}</Field>
            </div>
            <fieldset><legend className="text-sm font-medium">These deployments are down</legend>
              <div className="mt-2 flex flex-wrap gap-x-5 gap-y-2">{providers.map((p) => <label key={p.id} className="flex items-center gap-2 text-sm"><input type="checkbox" className="size-4 accent-(--primary)" checked={outages.includes(p.slug)} onChange={() => setOutages(outages.includes(p.slug) ? outages.filter((s) => s !== p.slug) : [...outages, p.slug])} />{p.name}</label>)}</div>
            </fieldset>
            <div>
              <Field label="A price changes">{(p) => <Select {...p} className="w-full sm:w-72" value="" onChange={(e) => setPrices({ ...prices, [e.target.value]: 100 })}><option value="" disabled>Choose a model</option>{refs.filter(({ ref }) => !(ref in prices)).map(({ id, ref }) => <option key={id} value={ref}>{ref}</option>)}</Select>}</Field>
              <ul className="mt-2 space-y-2">{Object.entries(prices).map(([ref, value]) => (
                <li key={ref} className="flex items-center gap-2 text-sm"><span className="min-w-0 truncate font-mono text-xs">{ref}</span><Input type="number" min={0} max={1000} required aria-label={`Price of ${ref} in percent of today's`} className="h-7 w-20" value={value} onChange={(e) => setPrices({ ...prices, [ref]: Number(e.target.value) })} /><span className="whitespace-nowrap text-muted-foreground">% of today</span>
                  <Button type="button" size="icon-xs" variant="ghost" aria-label={`Keep the price of ${ref}`} onClick={() => setPrices(Object.fromEntries(Object.entries(prices).filter(([k]) => k !== ref)))}><X /></Button></li>
              ))}</ul>
            </div>
          </div>
        </details>
        <div className="flex gap-2"><Button type="submit" size="sm" disabled={run.isPending || !alias}>Start simulation</Button><Button type="button" size="sm" variant="ghost" onClick={onCancel}>Cancel</Button></div>
      </form>
    </Card>
  );
}

function Fact({ name, value, hint, action }: { name: string; value: ReactNode; hint?: ReactNode; action?: ReactNode }) {
  return <div className="min-w-0 bg-card p-4"><p className="text-xs text-muted-foreground">{name}</p><p className="mt-1 text-xl font-semibold tabular-nums">{value}</p>{hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}{action}</div>;
}

const Code = ({ children }: { children: ReactNode }) => <span className="font-mono text-xs break-all">{children}</span>;

export function ReportView({ r, onShow }: { r: Report; onShow: (show: Show) => void }) {
  const { cost: c, cohort, lost } = r;
  const see = (show: Show, n: number, text: string) => n > 0 && <Button size="xs" variant="outline" className="mt-2" onClick={() => onShow(show)}>{text}</Button>;
  const sides: [string, (s: Side) => ReactNode][] = [
    ["Most requests to one deployment", (s) => (s.top_deployment ? `${s.top_deployment.deployment}, ${percent(s.top_deployment.share)}` : "–")],
    ["Has a fallback", (s) => percent(s.fallback_share)],
    ["Candidates without a price", (s) => percent(s.missing_price_share)],
  ];
  return (
    <div className="space-y-4">
      {r.confidence !== "normal" && <p role="status" className="rounded-md border border-warning/40 bg-warning/10 px-4 py-3 text-sm">{r.confidence === "insufficient" ? `Only ${plural(cohort.replayed, "request")} could be replayed. That is too few to conclude anything.` : `Only ${plural(cohort.replayed, "request")} could be replayed, so take the shares with care.`}</p>}
      <Card className="overflow-hidden">
        <div className="grid gap-px bg-border sm:grid-cols-2 lg:grid-cols-4">
          <Fact name="Cost, estimated" value={c.delta_micro == null ? "Nothing to compare" : c.delta_share == null ? signed(c.delta_micro) : `${c.delta_share > 0 ? "+" : ""}${percent(c.delta_share)}`}
            hint={c.delta_micro == null ? "No request is served by both policies" : <>{money(c.baseline_micro)} to {money(c.candidate_micro)} for the {plural(c.matched, "request")} that both serve, with the tokens they really had</>} />
          <Fact name="No longer served" value={count(lost.requests)} hint={lost.requests ? `${percent(lost.share)} of the requests. Not counted as a saving` : r.routable.neither ? `${plural(r.routable.neither, "request")} would be served by neither policy` : "Every request that is served now would still be"} action={see("lost", lost.requests, "Show them")} />
          <Fact name="Another first model" value={percent(r.changed.share)} hint={plural(r.changed.requests, "request")} action={see("changed", r.changed.requests, "Show them")} />
          <Fact name="Replayed" value={`${count(cohort.replayed)} of ${count(cohort.sampled)}`} hint={cohort.sampled < cohort.population ? `A sample of ${count(cohort.population)}` : "All requests in this time"} action={see("excluded", cohort.sampled - cohort.replayed, "Show what was left out")} />
        </div>
      </Card>
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader title="Which requests move" hint="Each row is the first choice now and then." />
          {r.changed.moves.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">Both policies start with the same model for every request.</p> : (
            <ul className="divide-y border-t">{r.changed.moves.slice(0, 12).map((m) => (
              <li key={`${m.from} ${m.to}`} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2.5 text-sm">
                <span className="flex min-w-0 flex-1 basis-60 flex-wrap items-center gap-2"><Code>{m.from ?? "Not served"}</Code><ArrowRight className="size-3.5 text-muted-foreground" aria-label="to" />{m.to ? <Code>{m.to}</Code> : <span className="text-destructive">Not served</span>}</span>
                <span className="text-muted-foreground tabular-nums">{plural(m.requests, "request")}</span><span className="w-24 text-right tabular-nums">{signed(m.delta_micro)}</span>
              </li>
            ))}</ul>
          )}
        </Card>
        <Card>
          <CardHeader title="What the policy would mean" />
          <div className="overflow-x-auto px-4 pb-4" tabIndex={0} role="region" aria-label="What the policy would mean"><table className="w-full text-sm">
            <thead><tr className="text-left text-xs text-muted-foreground"><th className="pb-2 font-normal"><span className="sr-only">Measure</span></th><th className="pb-2 text-right font-normal">Saved policy</th><th className="pb-2 pl-4 text-right font-normal">Tried</th></tr></thead>
            <tbody className="[&_td]:py-1.5 [&_th]:py-1.5 [&_th]:text-left [&_th]:font-normal [&_th]:text-muted-foreground">
              {sides.map(([name, read]) => <tr key={name}><th scope="row">{name}</th><td className="text-right tabular-nums">{read(r.baseline)}</td><td className="pl-4 text-right tabular-nums">{read(r.candidate)}</td></tr>)}
              <tr><th scope="row">What the first choices had measured before, median latency. Not a prediction</th>{r.latency ? <><td className="text-right tabular-nums">{duration(r.latency.baseline_ms)}</td><td className="pl-4 text-right tabular-nums">{duration(r.latency.candidate_ms)}</td></> : <td colSpan={2} className="text-right text-muted-foreground">Too few measurements</td>}</tr>
              {r.sensitivity?.map((s) => <tr key={s.output_percent}><th scope="row">{s.output_percent === 100 ? "Cost with the recorded answers" : `Scenario: other models write ${s.output_percent < 100 ? `${100 - s.output_percent}% less` : `${s.output_percent - 100}% more`}`}</th><td className="text-right tabular-nums">{money(s.baseline_micro)}</td><td className="pl-4 text-right tabular-nums">{money(s.candidate_micro)}{s.delta_share != null && <span className="block text-xs text-muted-foreground">{s.delta_share > 0 ? "+" : ""}{percent(s.delta_share)}</span>}</td></tr>)}
              {r.budget && <tr><th scope="row">Budget of {money(r.budget.limit_micro)}</th>{[r.budget.baseline, r.budget.candidate].map((b, i) => <td key={i} className="pl-4 text-right">{b.reached_at ? <>reached {dateTime(b.reached_at)}, {percent(b.refused_share)} refused</> : "not reached"}</td>)}</tr>}
            </tbody>
          </table></div>
        </Card>
        {(lost.reasons.length > 0 || r.candidate.exclusions.length > 0) && (
          <Card>
            <CardHeader title="Why models were not used" hint="In the policy tried. One request can appear in several rows." />
            <ul className="divide-y border-t">{r.candidate.exclusions.slice(0, 12).map((e) => (
              <li key={`${e.model} ${e.code}`} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2.5 text-sm"><span className="min-w-0 flex-1 basis-48"><Code>{e.model}</Code></span><span>{label(e.code)}{e.capability && <Badge className="ml-2">Cannot do it</Badge>}</span><span className="w-28 text-right text-muted-foreground tabular-nums">{plural(e.requests, "request")}</span></li>
            ))}</ul>
          </Card>
        )}
        <Card>
          <CardHeader title="How far to trust this" />
          <div className="space-y-4 px-4 pb-4 text-sm">
            <Definition items={[
              ["Really spent on these requests", money(r.observed.cost_micro)],
              ["Saved policy decides as Relay did then", r.agreement ? percent(r.agreement.share) : "Not compared: turns depend on what came before"],
              ...(c.window_delta_micro != null && cohort.sampled < cohort.population ? [["For all requests in this time", <>{signed(c.window_delta_micro)}{c.window_interval_micro && <span className="block text-xs text-muted-foreground">95% interval of the sampling alone: {signed(c.window_interval_micro[0])} to {signed(c.window_interval_micro[1])}</span>}</>] as [string, ReactNode]] : []),
              ...(c.without_tokens ? [["Without an answer to take tokens from", plural(c.without_tokens, "request")] as [string, ReactNode]] : []),
              ...(c.bounded ? [["Priced by an upper bound", plural(c.bounded, "request")] as [string, ReactNode]] : []),
              ...cohort.excluded.map((e) => [LEFT_OUT[e.reason] ?? label(e.reason), plural(e.requests, "request")] as [string, ReactNode]),
              ...r.unknown.map((u) => [`Not recorded: ${u.fact.replace(/_/g, " ")}`, plural(u.requests, "request")] as [string, ReactNode]),
            ]} />
            <ul className="list-disc space-y-1 pl-4 text-xs text-muted-foreground">{r.assumptions.map((a) => <li key={a}>{a}</li>)}</ul>
          </div>
        </Card>
      </div>
    </div>
  );
}

const Picked = ({ c }: { c: Choice | null }) => !c ? <span className="text-muted-foreground">–</span> : c.ranked[0] ? <span><Code>{c.ranked[0]}</Code><span className="block text-xs text-muted-foreground tabular-nums">{c.cost_micro == null ? "Cost unknown" : money(c.cost_micro)}</span></span> : (
  <span className="text-destructive">Not served<span className="block text-xs text-muted-foreground">{Object.entries(c.excluded).map(([m, [, why]]) => `${m}: ${why}`).join(". ")}</span></span>
);
const REPLAYED: ColumnDef<Replayed, unknown>[] = [
  { id: "at", header: "Request", enableSorting: false, cell: ({ row: { original: r } }) => <Link className="text-xs whitespace-nowrap text-primary hover:underline" href={`/app/requests?id=${r.request_id}`}>{dateTime(r.requested_at)}</Link> },
  { id: "served", header: "What happened", enableSorting: false, cell: ({ row: { original: { observed: o } } }) => o ? <span>{o.served ? <Code>{o.served}</Code> : label(o.status)}<span className="block text-xs text-muted-foreground tabular-nums">{money(o.cost_micro)}</span></span> : "–" },
  { id: "now", header: "Saved policy", enableSorting: false, cell: ({ row: { original: r } }) => r.excluded ? <span className="text-xs text-muted-foreground">{LEFT_OUT[r.excluded] ?? label(r.excluded)}</span> : <Picked c={r.baseline} /> },
  { id: "then", header: "Tried", enableSorting: false, cell: ({ row: { original: r } }) => <Picked c={r.candidate} /> },
];
const TITLES: Record<Show, string> = { all: "All requests", changed: "Requests with another first model", lost: "Requests that would no longer be served", excluded: "Requests that were left out" };

function RequestSheet({ id, show, onClose }: { id: string; show: Show | null; onClose: () => void }) {
  const { team } = useTeam();
  const found = useInfiniteQuery({
    queryKey: ["team", team.id, "simulated", id, show], enabled: !!show, initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => api<{ items: Replayed[]; next: number | null }>(`/teams/${team.id}/simulations/${id}/requests?show=${show}&after=${pageParam}`, { signal }),
    getNextPageParam: (page) => page.next,
  });
  const items = found.data?.pages.flatMap((p) => p.items);
  return (
    <Sheet open={!!show} onOpenChange={(on) => !on && onClose()}>
      <SheetContent className="w-full overflow-y-auto sm:max-w-4xl">
        <SheetHeader><SheetTitle>{show && TITLES[show]}</SheetTitle><SheetDescription>What happened is from the log and the ledger. The other two columns are estimates.</SheetDescription></SheetHeader>
        {found.error && !items ? <ErrorState error={found.error} retry={() => found.refetch()} /> : !items ? <Rows /> : <DataTable columns={REPLAYED} rows={items} rowId={(r) => String(r.position)} empty={<p className="p-4 text-sm text-muted-foreground">None.</p>} />}
        {found.hasNextPage && <div className="p-4"><Button variant="outline" size="sm" disabled={found.isFetchingNextPage} onClick={() => found.fetchNextPage()}>Show more</Button></div>}
      </SheetContent>
    </Sheet>
  );
}

function SimulationDetail({ id, onBack, onDraft }: { id: string; onBack: () => void; onDraft: (d: Draft) => void }) {
  const { team, can } = useTeam();
  const [show, setShow] = useState<Show | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [running, setRunning] = useState(true);
  const found = useTeamQuery<Detail>(`/simulations/${id}`, { refetchInterval: running ? 1000 : false });
  if (running && found.data && over(found.data)) setRunning(false);
  const cancel = useTeamMutation({ path: `/simulations/${id}/cancel`, success: "Simulation cancelled", refresh: ["/simulations"] });
  const remove = useTeamMutation({ method: "DELETE", path: `/simulations/${id}`, success: "Simulation deleted", refresh: ["/simulations?"] });
  const base = `/api/teams/${team.id}/simulations/${id}`;
  return (
    <div className="space-y-4">
      <Loaded query={found}>{(s) => (
        <>
          <div className="flex flex-wrap items-start gap-x-4 gap-y-3">
            <div className="min-w-0 flex-1 basis-72">
              <h2 className="flex flex-wrap items-center gap-2 font-medium break-words">{s.name} <StatusBadge status={s.status} /></h2>
              <p className="mt-1 text-sm text-muted-foreground">{s.alias} from {date(s.window_start)} to {date(s.window_end)}, {label(s.baseline.strategy).toLowerCase()} against {label(s.candidate.strategy).toLowerCase()}. An estimate from past requests: no model was called. Deleted {ago(s.expires_at)}.</p>
            </div>
            <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="ghost" onClick={onBack}>All simulations</Button>
              {s.report && <><Button size="sm" variant="outline" asChild><a href={`${base}/requests.csv`} download><Download /> CSV</a></Button><Button size="sm" variant="outline" asChild><a href={`${base}/report.json`} download><Download /> JSON</a></Button></>}
              {over(s) ? can("use_playground") && <Button size="sm" variant="ghost" onClick={() => setDeleting(true)}><Trash2 /> Delete</Button> : can("use_playground") && <Button size="sm" variant="outline" disabled={cancel.isPending} onClick={() => cancel.mutate()}>Cancel</Button>}
              {s.report && can("manage_config") && <Button size="sm" onClick={() => onDraft(s.candidate)}>Open as draft</Button>}
            </div>
          </div>
          {!over(s) && <Card className="space-y-2 p-4"><p role="status" className="text-sm">{count(s.done)} of {plural(s.sampled, "request")} replayed</p><Meter percent={(100 * s.done) / s.sampled} /></Card>}
          {s.status === "stopped" && <Card className="p-4 text-sm">{STOPPED[s.stop_reason ?? ""] ?? `It stopped: ${label(s.stop_reason ?? "unknown")}.`}</Card>}
          {s.report && <ReportView r={s.report} onShow={setShow} />}
        </>
      )}</Loaded>
      <RequestSheet id={id} show={show} onClose={() => setShow(null)} />
      <Confirm open={deleting} onOpenChange={setDeleting} title="Delete this simulation?" action="Delete" pending={remove.isPending} onConfirm={() => remove.mutate(undefined, { onSuccess: onBack })}>Its report and its list of requests are deleted. The requests themselves stay in the log.</Confirm>
    </div>
  );
}

export function Simulations({ id, onOpen, onNew, onDraft }: { id: string | null; onOpen: (id: string | null) => void; onNew: () => void; onDraft: (d: Draft) => void }) {
  const { can } = useTeam();
  const list = useTeamQuery<Listed[]>("/simulations", { enabled: !id, staleTime: 0 });
  if (id) return <SimulationDetail key={id} id={id} onBack={() => onOpen(null)} onDraft={onDraft} />;
  const create = can("use_playground") && <Button size="sm" onClick={onNew}><Plus /> New simulation</Button>;
  const columns: ColumnDef<Listed, unknown>[] = [
    { id: "name", header: "Simulation", enableSorting: false, cell: ({ row: { original: s } }) => <span><span className="block max-w-80 truncate">{s.name}</span><span className="text-xs text-muted-foreground">{ago(s.created_at)}{s.created_by && ` by ${s.created_by}`}</span></span> },
    { id: "status", header: "Status", enableSorting: false, cell: ({ row }) => <StatusBadge status={row.original.status} /> },
    { id: "requests", header: "Requests", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => count(row.original.sampled) },
    { id: "cost", header: "Cost, estimated", enableSorting: false, meta: { align: "right" }, cell: ({ row: { original: s } }) => s.delta_micro == null ? "–" : `${signed(s.delta_micro)}${s.delta_share == null ? "" : ` (${percent(s.delta_share)})`}` },
    { id: "lost", header: "No longer served", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => count(row.original.lost) },
  ];
  return (
    <Card>
      <CardHeader title="Simulations" hint="What another policy would have decided about past requests, and what that would have cost." actions={create} />
      <Loaded query={list}>{(rows) => <DataTable columns={columns} rows={rows} rowId={(s) => s.id} onRowClick={(s) => onOpen(s.id)} rowLabel={(s) => `Open ${s.name}`} empty={<EmptyState icon={FlaskConical} title="No simulations yet" action={create}>Try a policy on past requests before you save it.</EmptyState>} />}</Loaded>
    </Card>
  );
}
