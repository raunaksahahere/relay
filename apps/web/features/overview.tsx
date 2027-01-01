"use client";

import { ArrowDownRight, ArrowUpRight, FlaskConical, KeyRound, MessageSquare, Wallet } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { TimeChart, BarList, providerColor, series } from "@/components/charts";
import { Badge, Card, CardHeader, EmptyState, ErrorState, Loaded, Meter, PageHeader, StatusBadge } from "@/components/common";
import { RangePicker } from "@/components/range-picker";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useEvents } from "@/hooks/use-events";
import { useRange } from "@/hooks/use-range";
import { useTeam, useTeamQuery } from "@/hooks/use-session";
import { ago, count, duration, label, money, percent } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Alert, Breakdown, LiveProvider, Overview, Point, RequestRow } from "@/types/api";

/** Relative change against the previous window. `good` says which direction is welcome. */
export function Delta({ now, before, good }: { now: number | null; before: number | null; good?: "up" | "down" }) {
  if (now == null || !before) return null;
  const change = (now - before) / before;
  if (Math.abs(change) < 0.005) return <span className="text-xs text-muted-foreground">no change</span>;
  const up = change > 0;
  const Icon = up ? ArrowUpRight : ArrowDownRight;
  const tone = !good ? "text-muted-foreground" : (good === "up") === up ? "text-success" : "text-destructive";
  return (
    <span className={cn("inline-flex items-center text-xs tabular-nums", tone)} title="Compared with the previous period">
      <Icon className="size-3.5" aria-hidden /><span className="sr-only">{up ? "up" : "down"}</span>
      {Math.abs(change) >= 9.995 ? ">10x" : `${Math.abs(change * 100).toFixed(Math.abs(change) < 0.1 ? 1 : 0)}%`}
    </span>
  );
}

function Stat({ name, value, children }: { name: string; value: string; children?: React.ReactNode }) {
  return (
    <div className="bg-card px-4 py-3.5">
      <p className="text-xs text-muted-foreground">{name}</p>
      <p className="mt-1 flex flex-wrap items-baseline gap-x-2"><span className="text-xl font-semibold tracking-tight">{value}</span>{children}</p>
    </div>
  );
}

export function StatGrid({ data }: { data: Overview | undefined }) {
  if (!data) return <Skeleton className="h-44 w-full rounded-lg" />;
  const { current: c, previous: p, tightest_budget: budget } = data;
  return (
    <div className="grid grid-cols-2 gap-px overflow-hidden rounded-lg border bg-border md:grid-cols-5">
      <Stat name="Requests" value={count(c.requests)}><Delta now={c.requests} before={p.requests} /></Stat>
      <Stat name="Success rate" value={percent(c.success_rate, 2)}><Delta now={c.success_rate} before={p.success_rate} good="up" /></Stat>
      <Stat name="P50 latency" value={duration(c.p50_ms)}><Delta now={c.p50_ms} before={p.p50_ms} good="down" /></Stat>
      <Stat name="P95 latency" value={duration(c.p95_ms)}><Delta now={c.p95_ms} before={p.p95_ms} good="down" /></Stat>
      <Stat name="Spending" value={money(c.cost_micro)}><Delta now={c.cost_micro} before={p.cost_micro} good="down" /></Stat>
      <Stat name="Tokens" value={count(c.input_tokens + c.output_tokens)}><Delta now={c.input_tokens + c.output_tokens} before={p.input_tokens + p.output_tokens} /></Stat>
      <Stat name="Active providers" value={`${data.active_providers} of ${data.enabled_providers}`} />
      <Stat name="Cache hit rate" value={percent(c.cache_hit_rate)}><Delta now={c.cache_hit_rate} before={p.cache_hit_rate} good="up" /></Stat>
      <Stat name="Fallback rate" value={percent(c.fallback_rate)}><Delta now={c.fallback_rate} before={p.fallback_rate} good="down" /></Stat>
      <Stat name={budget ? `Budget used: ${budget.name}` : "Budget used"} value={budget ? `${budget.used_percent.toFixed(1)}%` : "No budget"}>
        {budget && <Meter percent={budget.used_percent} className="h-1.5 w-full self-center" />}
      </Stat>
    </div>
  );
}

type LiveRequest = Pick<RequestRow, "requested_model" | "provider" | "status" | "latency_ms" | "cost_micro" | "created_at" | "fallback_count" | "cache_status"> & { id: string };
type StreamEvent = { type: string; request_id: string } & Omit<LiveRequest, "id">;

function LiveActivity() {
  const { team } = useTeam();
  const recent = useTeamQuery<{ items: RequestRow[] }>("/requests?limit=9");
  const [live, setLive] = useState<{ team: string; items: LiveRequest[] }>({ team: team.id, items: [] });
  const connected = useEvents<StreamEvent>(`/teams/${team.id}/events`, (event) => {
    if (event.type !== "request") return;
    setLive((old) => ({ team: team.id, items: [{ ...event, id: event.request_id }, ...(old.team === team.id ? old.items : [])].slice(0, 9) }));
  });
  const fresh = live.team === team.id ? live.items : [];
  return (
    <Card className="lg:col-span-2">
      <CardHeader title="Live activity" actions={
        <>
          <Badge tone={connected ? "good" : "neutral"} dot>{connected ? "Live" : "Connecting"}</Badge>
          <Button asChild variant="ghost" size="xs"><Link href="/app/requests">View all</Link></Button>
        </>
      } />
      <Loaded query={recent}>
        {(data) => {
          const seen = new Set(fresh.map((r) => r.id));
          const rows: LiveRequest[] = [...fresh, ...data.items.filter((r) => !seen.has(r.id))].slice(0, 9);
          return rows.length === 0 ? (
            <EmptyState icon={MessageSquare} title="No requests yet" action={<Button asChild size="sm"><Link href="/app/start">Send the first one</Link></Button>} />
          ) : (
            <ul className="pb-2 text-sm">
              {rows.map((r) => (
                <li key={r.id}>
                  <Link href={`/app/requests?id=${r.id}`} className="flex h-9 items-center gap-3 px-4 outline-none hover:bg-accent/60 focus-visible:bg-accent">
                    <StatusBadge status={r.status} />
                    <span className="min-w-0 flex-1 truncate font-mono text-xs">{r.requested_model}</span>
                    <span className="hidden w-32 truncate text-xs text-muted-foreground sm:block">{r.cache_status === "hit" ? "cache" : (r.provider ?? "–")}{r.fallback_count > 0 && " (fallback)"}</span>
                    <span className="w-16 text-right text-xs tabular-nums">{duration(r.latency_ms)}</span>
                    <span className="hidden w-20 text-right text-xs tabular-nums md:block">{money(r.cost_micro)}</span>
                    <span className="w-16 text-right text-xs text-muted-foreground">{ago(r.created_at)}</span>
                  </Link>
                </li>
              ))}
            </ul>
          );
        }}
      </Loaded>
    </Card>
  );
}

function ProviderStatus() {
  const live = useTeamQuery<{ providers: LiveProvider[] }>("/analytics/live", { refetchInterval: 5_000 });
  return (
    <Card>
      <CardHeader title="Provider status" actions={<Button asChild variant="ghost" size="xs"><Link href="/app/providers">Manage</Link></Button>} />
      <Loaded query={live}>
        {({ providers }) => providers.length === 0 ? (
          <p className="px-4 pb-5 text-sm text-muted-foreground">No provider is enabled.</p>
        ) : (
          <ul className="pb-2">
            {providers.map((p) => (
              <li key={p.slug} className="flex min-h-10 items-center gap-2.5 px-4 text-sm">
                <span className="size-2 rounded-[2px]" style={{ background: providerColor(p.slug) }} aria-hidden />
                <span className="min-w-0 flex-1 truncate">{p.name}</span>
                <span className="text-xs text-muted-foreground tabular-nums">{duration(p.latency_ms)}</span>
                <StatusBadge status={p.breaker === "closed" ? p.health : p.breaker} text={p.breaker === "closed" ? undefined : `Circuit ${label(p.breaker).toLowerCase()}`} />
              </li>
            ))}
          </ul>
        )}
      </Loaded>
    </Card>
  );
}

/** The one line to read first: can requests be served, and how old is what you see. */
function Health() {
  const live = useTeamQuery<{ providers: LiveProvider[]; gateway: "healthy" | "unavailable" | null }>("/analytics/live", { refetchInterval: 5_000 });
  const alerts = useTeamQuery<Alert[]>("/alerts?status=live", { refetchInterval: 15_000 });
  if (!live.data) return null;
  const { providers, gateway } = live.data;
  const down = providers.filter((p) => p.breaker === "open" || p.health === "unavailable").length;
  const open = alerts.data?.filter((a) => a.status === "open").length ?? 0;
  const [tone, text] = gateway === "unavailable" ? (["bad", "The gateway is not answering"] as const)
    : providers.length === 0 ? (["warn", "No provider is enabled"] as const)
    : down === providers.length ? (["bad", "No provider can take requests"] as const)
    : down > 0 ? (["warn", `${down} of ${providers.length} providers unavailable`] as const)
    : (["good", "Serving normally"] as const);
  return (
    <div role="status" className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border bg-card px-4 py-2.5 text-sm">
      <Badge tone={tone} dot>{text}</Badge>
      {gateway === "healthy" && <span className="text-muted-foreground">Gateway healthy</span>}
      {open > 0 && <Link href="/app/alerts" className="underline underline-offset-4">{open} open alert{open === 1 ? "" : "s"}</Link>}
      <span className="ml-auto text-xs text-muted-foreground">Checked {new Date(live.dataUpdatedAt).toLocaleTimeString()}</span>
    </div>
  );
}

function AlertsCard() {
  const alerts = useTeamQuery<Alert[]>("/alerts?status=all", { refetchInterval: 15_000 });
  return (
    <Card>
      <CardHeader title="Alerts and recent incidents" actions={<Button asChild variant="ghost" size="xs"><Link href="/app/alerts">View all</Link></Button>} />
      <Loaded query={alerts}>
        {(items) => items.length === 0 ? (
          <p className="px-4 pb-5 text-sm text-muted-foreground">Nothing has triggered an alert.</p>
        ) : (
          <ul className="pb-2">
            {[...items].sort((a, b) => Number(a.status === "resolved") - Number(b.status === "resolved")).slice(0, 5).map((a) => (
              <li key={a.id} className="flex items-start gap-2.5 px-4 py-2 text-sm">
                <div className="min-w-0 flex-1">
                  <p className="truncate">{a.title}</p>
                  <p className="text-xs text-muted-foreground">{ago(a.last_seen_at)}</p>
                </div>
                <StatusBadge status={a.status === "open" ? a.severity : a.status} />
              </li>
            ))}
          </ul>
        )}
      </Loaded>
    </Card>
  );
}

const ACTIONS = [
  { href: "/app/playground", label: "Send a test request", icon: MessageSquare, needs: "use_playground" },
  { href: "/app/lab", label: "Simulate an outage", icon: FlaskConical, needs: "use_lab" },
  { href: "/app/keys?create=1", label: "Create an API key", icon: KeyRound, needs: "manage_keys" },
  { href: "/app/budgets?create=1", label: "Set a budget", icon: Wallet, needs: "manage_config" },
] as const;

function QuickActions() {
  const { can } = useTeam();
  const actions = ACTIONS.filter((a) => can(a.needs));
  if (actions.length === 0) return null;
  return (
    <Card>
      <CardHeader title="Quick actions" />
      <ul className="px-2 pb-2">
        {actions.map((a) => (
          <li key={a.href}><Link href={a.href} className="flex h-9 items-center gap-2.5 rounded-md px-2 text-sm outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring"><a.icon className="size-4 text-muted-foreground" aria-hidden />{a.label}</Link></li>
        ))}
      </ul>
    </Card>
  );
}

export function useAnalytics(range: ReturnType<typeof useRange>) {
  const options = { refetchInterval: range.refetchInterval };
  return {
    overview: useTeamQuery<Overview>(`/analytics/overview?${range.query}`, options),
    points: useTeamQuery<Point[]>(`/analytics/timeseries?${range.query}`, options),
    breakdown: useTeamQuery<Breakdown>(`/analytics/breakdown?${range.query}`, options),
  };
}

export const VOLUME = [
  { key: "success", label: "Successful", color: series(1) },
  { key: "refused", label: "Refused by a limit", color: series(4) },
  { key: "failed", label: "Failed", color: "var(--destructive)" },
] as const;
export const LATENCY = [
  { key: "p50_ms", label: "P50", color: series(3) },
  { key: "p95_ms", label: "P95", color: series(1) },
  { key: "p99_ms", label: "P99", color: series(6) },
] as const;

export function OverviewPage() {
  const range = useRange();
  const { overview, points, breakdown } = useAnalytics(range);
  const bucket = overview.data?.window.bucket_seconds ?? 1800;
  const b = breakdown.data;
  const failed = overview.error ?? points.error ?? breakdown.error;
  const o = overview.data;
  return (
    <>
      <PageHeader title="Overview" actions={<RangePicker value={range} />} description={
        o && o.generated_requests > 0 ? `${count(o.generated_requests)} of ${count(o.current.requests)} requests in this period are generated demo data, not real provider traffic.` : undefined
      } />
      {failed && !(o && points.data && b) ? <Card><ErrorState error={failed} retry={() => { overview.refetch(); points.refetch(); breakdown.refetch(); }} /></Card> : (
        <div className="space-y-4">
          <Health />
          <StatGrid data={o} />
          <div className="grid gap-4 lg:grid-cols-3">
            <TimeChart className="lg:col-span-2" title="Request volume" data={points.data} series={[...VOLUME]} kind="stack" format={count} bucket={bucket} />
            <TimeChart title="Latency" hint="Successful requests" data={points.data} series={[...LATENCY]} kind="line" format={duration} bucket={bucket} />
          </div>
          <div className="grid gap-4 lg:grid-cols-3">
            <LiveActivity />
            <div className="space-y-4"><ProviderStatus /><QuickActions /></div>
          </div>
          <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <TimeChart title="Spending" data={points.data} series={[{ key: "cost_micro", label: "Cost", color: series(1) }]} kind="area" format={money} bucket={bucket} />
            <BarList title="Requests by provider" rows={b?.requests_by_provider.map((r) => ({ label: r.provider, value: r.requests, color: providerColor(r.provider) }))} format={count} />
            <BarList title="Tokens by model" rows={b?.cost_by_model.map((r) => ({ label: r.model, value: r.input_tokens + r.output_tokens })).sort((x, y) => y.value - x.value)} format={count} />
            <BarList title="Errors" rows={b?.errors.map((r) => ({ label: label(r.error_code), value: r.count, color: "var(--destructive)" }))} format={count} />
          </div>
          <AlertsCard />
        </div>
      )}
    </>
  );
}
