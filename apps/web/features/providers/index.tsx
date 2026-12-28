"use client";

import type { ColumnDef } from "@tanstack/react-table";
import { LayoutGrid, Plus, Search, Server, Table2 } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, useSyncExternalStore } from "react";

import { Badge, Card, EmptyState, Loaded, PageHeader, Select, SimulatedBadge, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { DiagnosisBadge, Mark, REFRESH } from "@/features/providers/shared";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, count, duration, label, money, percent } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Provider } from "@/types/api";

const enabledModels = (p: Provider) => p.models.filter((m) => m.enabled).length;
const success = (p: Provider) => (p.error_rate_24h == null ? null : 1 - p.error_rate_24h);
export const needsKey = (p: Provider) => p.needs_credential && !p.credential_hint;

function Names({ p }: { p: Provider }) {
  return <span className="flex flex-wrap items-center gap-2"><Link href={`/app/providers/${p.slug}`} className="font-medium outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring">{p.name}</Link>{p.simulated ? <SimulatedBadge /> : p.is_local && <Badge>Local</Badge>}{!p.engine_supported && <Badge tone="warn">Needs the Rust gateway</Badge>}</span>;
}

function Toggle({ p }: { p: Provider }) {
  const { can } = useTeam();
  const toggle = useTeamMutation<boolean>({ method: "PATCH", path: `/providers/${p.id}`, body: (enabled) => ({ enabled }), refresh: REFRESH });
  return <Switch aria-label={`Enable ${p.name}`} checked={p.enabled} disabled={!can("manage_config") || toggle.isPending || (needsKey(p) && !p.enabled)} onCheckedChange={(v) => toggle.mutate(v)} />;
}

function ProviderCard({ p }: { p: Provider }) {
  const stat = (name: string, value: string, title?: string) => <div key={name} title={title}><dt className="text-xs text-muted-foreground">{name}</dt><dd className="mt-0.5 text-sm tabular-nums">{value}</dd></div>;
  return (
    <Card className="flex flex-col" data-testid={`provider-${p.slug}`}>
      <div className="flex items-start gap-3 p-4 pb-3">
        <Mark preset={p.preset} />
        <div className="min-w-0 flex-1"><h2 className="text-sm"><Names p={p} /></h2><p className="mt-0.5 truncate font-mono text-xs text-muted-foreground">{p.slug}</p></div>
        <Toggle p={p} />
      </div>
      <div className="flex flex-wrap gap-1.5 px-4">
        <DiagnosisBadge status={p.diagnosis.status} />
        {p.enabled && p.breaker !== "closed" && <StatusBadge status={p.breaker} text={`Circuit ${label(p.breaker).toLowerCase()}`} />}
      </div>
      {p.diagnosis.remedy && p.enabled && <p className="px-4 pt-2 text-xs text-muted-foreground">{p.diagnosis.message} {p.diagnosis.remedy}</p>}
      <dl className="mt-auto grid grid-cols-3 gap-x-4 gap-y-3 p-4">
        {stat("Models on", `${enabledModels(p)} of ${count(Math.max(p.models.length, p.discovery.available))}`, "Enabled models, of those configured or offered")}
        {stat("Attempts, 24h", count(p.requests_24h))}
        {stat("Success", percent(success(p)))}
        {stat("Median", duration(p.p50_latency_ms_24h))}
        {stat("P95", duration(p.p95_latency_ms_24h))}
        {stat("Cost, 24h", money(p.cost_micro_24h))}
      </dl>
      <p className="border-t px-4 py-2.5 text-xs text-muted-foreground">{p.last_check ? `Checked ${ago(p.last_check)}` : "Not checked yet"}{!p.simulated && (p.discovery.discovered_at ? `, models refreshed ${ago(p.discovery.discovered_at)}` : ", models never refreshed")}</p>
    </Card>
  );
}

const right = { align: "right" as const };
const COLUMNS: ColumnDef<Provider, unknown>[] = [
  { id: "name", header: "Provider", accessorKey: "name", cell: ({ row: { original: p } }) => <div className="flex items-center gap-2.5"><Mark preset={p.preset} className="size-7 text-[10px]" /><div><Names p={p} /><span className="font-mono text-xs text-muted-foreground">{p.slug}</span></div></div> },
  { id: "health", header: "Health", accessorFn: (p) => p.diagnosis.status, cell: ({ row: { original: p } }) => <DiagnosisBadge status={p.diagnosis.status} /> },
  { id: "circuit", header: "Circuit", accessorKey: "breaker", cell: ({ row: { original: p } }) => (p.enabled ? <StatusBadge status={p.breaker} /> : "–") },
  { id: "models", header: "Models on", accessorFn: enabledModels, meta: right, cell: ({ row: { original: p } }) => `${enabledModels(p)} of ${count(Math.max(p.models.length, p.discovery.available))}` },
  { id: "requests", header: "Attempts, 24h", accessorKey: "requests_24h", meta: right, cell: ({ row: { original: p } }) => count(p.requests_24h) },
  { id: "success", header: "Success", accessorFn: (p) => success(p) ?? -1, meta: right, cell: ({ row: { original: p } }) => percent(success(p)) },
  { id: "p50", header: "Median", accessorFn: (p) => p.p50_latency_ms_24h ?? -1, meta: right, cell: ({ row: { original: p } }) => duration(p.p50_latency_ms_24h) },
  { id: "p95", header: "P95", accessorFn: (p) => p.p95_latency_ms_24h ?? -1, meta: right, cell: ({ row: { original: p } }) => duration(p.p95_latency_ms_24h) },
  { id: "cost", header: "Cost, 24h", accessorKey: "cost_micro_24h", meta: right, cell: ({ row: { original: p } }) => money(p.cost_micro_24h) },
  { id: "check", header: "Checked", accessorFn: (p) => p.last_check ?? "", cell: ({ row: { original: p } }) => ago(p.last_check) },
  { id: "discovery", header: "Models refreshed", accessorFn: (p) => p.discovery.discovered_at ?? "", cell: ({ row: { original: p } }) => (p.simulated ? "–" : ago(p.discovery.discovered_at)) },
  { id: "enabled", header: "On", enableSorting: false, cell: ({ row: { original: p } }) => <Toggle p={p} /> },
];

const VIEW = "relay:providers-view";
const listeners = new Set<() => void>();
const subscribe = (f: () => void) => { listeners.add(f); return () => { listeners.delete(f); }; };

export function ProvidersPage() {
  const { can } = useTeam();
  const router = useRouter();
  const providers = useTeamQuery<Provider[]>("/providers", { refetchInterval: 10_000 });
  const view = useSyncExternalStore(subscribe, () => localStorage.getItem(VIEW) ?? "grid", () => "grid");
  const setView = (v: string) => { localStorage.setItem(VIEW, v); listeners.forEach((f) => f()); };
  const [search, setSearch] = useState("");
  const [state, setState] = useState("");
  const add = can("manage_config") && <Button asChild size="sm"><Link href="/app/providers/new"><Plus /> Add provider</Link></Button>;
  return (
    <>
      <PageHeader title="Providers" description="Where Relay can send requests. Each deployment has its own endpoint, key, models and limits." actions={add} />
      <Loaded query={providers}>{(rows) => {
        const wanted = search.trim().toLowerCase();
        const shown = rows
          .filter((p) => `${p.name} ${p.slug} ${p.provider_name}`.toLowerCase().includes(wanted))
          .filter((p) => !state || (state === "attention" ? p.enabled && !["healthy", "unknown"].includes(p.diagnosis.status) : state === "on" ? p.enabled : !p.enabled))
          .sort((a, b) => Number(b.enabled) - Number(a.enabled) || a.priority - b.priority || a.slug.localeCompare(b.slug));
        if (rows.length === 0) return <Card><EmptyState icon={Server} title="No providers yet" action={add}>Connect a hosted API or a server of your own.</EmptyState></Card>;
        return (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative min-w-48 flex-1 sm:max-w-72"><Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden /><Input type="search" aria-label="Search deployments" placeholder="Search" className="h-8 pl-8" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
              <Select aria-label="State" value={state} onChange={(e) => setState(e.target.value)}><option value="">All states</option><option value="on">Enabled</option><option value="off">Disabled</option><option value="attention">Needs attention</option></Select>
              <div role="group" aria-label="View" className="ml-auto flex rounded-md border p-0.5">{([["grid", "Cards", LayoutGrid], ["table", "Table", Table2]] as const).map(([id, name, Icon]) => <button key={id} type="button" aria-label={name} title={name} aria-pressed={view === id} onClick={() => setView(id)} className={cn("flex size-7 items-center justify-center rounded text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", view === id && "bg-accent text-foreground")}><Icon className="size-4" aria-hidden /></button>)}</div>
            </div>
            {shown.length === 0 ? <Card><EmptyState icon={Search} title="No deployment matches" action={<Button size="sm" variant="outline" onClick={() => { setSearch(""); setState(""); }}>Clear filters</Button>} /></Card>
              : view === "table" ? <Card><DataTable columns={COLUMNS} rows={shown} rowId={(p) => p.id} rowLabel={(p) => p.name} onRowClick={(p) => router.push(`/app/providers/${p.slug}`)} /></Card>
              : <div className="grid gap-4 md:grid-cols-2 2xl:grid-cols-3">{shown.map((p) => <ProviderCard key={p.id} p={p} />)}</div>}
          </div>
        );
      }}</Loaded>
    </>
  );
}
