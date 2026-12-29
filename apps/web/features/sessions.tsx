"use client";

import type { ColumnDef } from "@tanstack/react-table";
import { useInfiniteQuery } from "@tanstack/react-query";
import { ArrowRight, FileInput, FolderKanban, Layers, UserRound } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Badge, Card, CardHeader, Confirm, Definition, EmptyState, ErrorState, Loaded, PageHeader, Rows, Select, SimulatedBadge, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { api } from "@/lib/api";
import { count, dateTime, duration, label, money } from "@/lib/format";

interface Group {
  name: string; first_at: string; last_at: string; requests: number; failed: number; with_fallback: number;
  models: number; project: string | null; sessions: number; cost_micro: number; input_tokens: number; output_tokens: number;
}

interface Item {
  id: string; created_at: string; status: string; error_code: string | null; api_key_name: string | null; source: string;
  requested_model: string; served_by: string | null; changed_from: string | null;
  attempts: { provider: string; model: string; status: string; error_class: string | null }[];
  latency_ms: number | null; ttft_ms: number | null; stream: boolean; input_tokens: number; output_tokens: number;
  tools_offered: number; tools_called: number; cost_micro: number; cost_status: string; cache_status: string; simulated: boolean;
}

interface Detail {
  session_id: string; first_at: string; last_at: string; requests: number; failed: number; with_fallback: number;
  projects: string[]; end_users: string[]; cost_micro: number; unconfirmed_micro: number;
  input_tokens: number; output_tokens: number; cached_input_tokens: number;
  models: { provider: string; model: string; cost_micro: number; input_tokens: number; output_tokens: number }[];
  items: Item[]; next_cursor: string | null;
}

interface Imported {
  cost_micro: number; records: number;
  models: { source: string; provider: string; model: string; records: number; input_tokens: number; output_tokens: number; cost_micro: number; records_without_cost: number }[];
  files: { id: string; source: string; file_name: string; records: number; duplicates: number; created_at: string }[];
}

const tokens: ColumnDef<Group, unknown> = { id: "tokens", header: "Tokens", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => count(row.original.input_tokens + row.original.output_tokens) };
const cost: ColumnDef<Group, unknown> = { id: "cost", header: "Cost", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => money(row.original.cost_micro) };
const requests: ColumnDef<Group, unknown> = { id: "requests", header: "Requests", enableSorting: false, meta: { align: "right" }, cell: ({ row: { original: g } }) => <span>{count(g.requests)}{g.failed > 0 && <span className="text-destructive"> ({g.failed} failed)</span>}</span> };
const last: ColumnDef<Group, unknown> = { id: "last", header: "Last request", enableSorting: false, cell: ({ row }) => <span className="text-muted-foreground tabular-nums">{dateTime(row.original.last_at)}</span> };
const name = (header: string): ColumnDef<Group, unknown> => ({ id: "name", header, enableSorting: false, cell: ({ row }) => <span className="block max-w-72 truncate font-mono text-xs">{row.original.name}</span> });

const SESSION: ColumnDef<Group, unknown>[] = [
  last, name("Session"),
  { id: "project", header: "Project", enableSorting: false, cell: ({ row }) => row.original.project ?? "–" },
  requests,
  { id: "models", header: "Models", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => row.original.models },
  tokens, cost,
];
const group = (header: string): ColumnDef<Group, unknown>[] => [
  name(header), requests,
  { id: "sessions", header: "Sessions", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => count(row.original.sessions) },
  tokens, cost, last,
];

function Step({ item: i }: { item: Item }) {
  const failed = i.attempts.filter((a) => a.error_class);
  return (
    <li className="py-3 text-sm">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <StatusBadge status={i.status} />
        <span className="font-mono text-xs break-all">{i.served_by ?? i.requested_model}</span>
        {i.simulated && <SimulatedBadge />}
        <Link href={`/app/requests?id=${i.id}`} className="ml-auto text-xs text-primary hover:underline">Inspect</Link>
      </div>
      {i.changed_from && <p className="mt-1 flex items-center gap-1 text-xs"><Badge tone="info">Model changed</Badge><span className="font-mono">{i.changed_from}</span><ArrowRight className="size-3" aria-label="to" /><span className="font-mono">{i.served_by}</span></p>}
      {failed.map((a, n) => <p key={n} className="mt-1 text-xs text-destructive">{a.provider}/{a.model} failed: {label(a.error_class).toLowerCase()}</p>)}
      <p className="mt-1 text-xs text-muted-foreground">
        {[
          dateTime(i.created_at), duration(i.latency_ms), i.stream && i.ttft_ms != null && `first output after ${duration(i.ttft_ms)}`,
          `${count(i.input_tokens)} in, ${count(i.output_tokens)} out`,
          i.tools_offered > 0 && `${i.tools_called} tool call${i.tools_called === 1 ? "" : "s"}`,
          i.cache_status === "hit" && "from Relay's cache", money(i.cost_micro),
        ].filter(Boolean).join(" · ")}
      </p>
    </li>
  );
}

function SessionView({ id }: { id: string }) {
  const { team } = useTeam();
  const query = useInfiniteQuery({
    queryKey: ["team", team.id, "/sessions", id],
    queryFn: ({ pageParam, signal }) => api<Detail>(`/teams/${team.id}/sessions/${encodeURIComponent(id)}${pageParam ? `?cursor=${encodeURIComponent(pageParam)}` : ""}`, { signal }),
    initialPageParam: "",
    getNextPageParam: (page) => page.next_cursor,
  });
  if (query.error && !query.data) return <ErrorState error={query.error} retry={() => query.refetch()} />;
  if (!query.data) return <Rows n={8} />;
  const s = query.data.pages[0]!;
  return (
    <div className="space-y-5">
      <Definition items={[
        ["Requests", `${count(s.requests)}${s.failed ? `, ${s.failed} failed` : ""}${s.with_fallback ? `, ${s.with_fallback} with a fallback` : ""}`],
        ["Cost", `${money(s.cost_micro)}${s.unconfirmed_micro ? `, of it ${money(s.unconfirmed_micro)} estimated` : ""}`],
        ["Tokens", `${count(s.input_tokens)} in, ${count(s.output_tokens)} out${s.cached_input_tokens ? `, ${count(s.cached_input_tokens)} from the provider's cache` : ""}`],
        ["From", dateTime(s.first_at)], ["To", dateTime(s.last_at)],
        ...(s.projects.length ? [["Project", s.projects.join(", ")] as [string, string]] : []),
        ...(s.end_users.length ? [["End user", <span key="u" className="font-mono text-xs">{s.end_users.join(", ")}</span>] as [string, React.ReactNode]] : []),
      ]} />
      {s.models.length > 1 && <Definition className="border-t pt-4" items={s.models.map((m) => [`${m.provider}/${m.model}`, money(m.cost_micro)])} />}
      <ol className="divide-y border-t" aria-label="Requests of this session">{query.data.pages.flatMap((p) => p.items).map((i) => <Step key={i.id} item={i} />)}</ol>
      {query.hasNextPage && <Button variant="ghost" size="sm" disabled={query.isFetchingNextPage} onClick={() => query.fetchNextPage()}>Load more</Button>}
    </div>
  );
}

function ImportedUsage({ range }: { range: string }) {
  const { can } = useTeam();
  const query = useTeamQuery<Imported>(`/imported-usage?range=${range}`);
  const [removing, setRemoving] = useState<Imported["files"][number] | null>(null);
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/imported-usage/${id}`, success: "Import removed" });
  return (
    <Loaded query={query}>
      {(d) => d.files.length === 0 ? (
        <EmptyState icon={FileInput} title="No usage was imported">Add another tool&apos;s export with <code>relay import-usage</code>. It is shown here and nowhere else, and never counts against a budget.</EmptyState>
      ) : (
        <div className="divide-y">
          <Definition className="p-4" items={[["Imported cost", money(d.cost_micro)], ["Records", count(d.records)], ["Measured by", "The tools named below, not by Relay"]]} />
          <ul className="divide-y">{d.models.map((m) => (
            <li key={`${m.source} ${m.provider} ${m.model}`} className="flex flex-wrap items-baseline gap-x-3 px-4 py-2.5 text-sm">
              <span className="font-mono text-xs">{m.provider}/{m.model}</span><Badge>{m.source}</Badge>
              <span className="ml-auto text-xs text-muted-foreground">{count(m.input_tokens)} in, {count(m.output_tokens)} out{m.records_without_cost > 0 && `, ${m.records_without_cost} without a cost`}</span>
              <span className="tabular-nums">{money(m.cost_micro)}</span>
            </li>
          ))}</ul>
          <ul className="divide-y">{d.files.map((f) => (
            <li key={f.id} className="flex flex-wrap items-center gap-x-3 px-4 py-2.5 text-sm">
              <span className="break-all">{f.file_name}</span>
              <span className="text-xs text-muted-foreground">{f.source}, {count(f.records)} records, {dateTime(f.created_at)}</span>
              {can("manage_config") && <Button variant="ghost" size="xs" className="ml-auto" aria-label={`Remove ${f.file_name}`} onClick={() => setRemoving(f)}>Remove</Button>}
            </li>
          ))}</ul>
          <Confirm open={removing !== null} onOpenChange={(open) => !open && setRemoving(null)} title={`Remove ${removing?.file_name ?? "this import"}?`} action="Remove" pending={remove.isPending} onConfirm={() => removing && remove.mutate(removing.id, { onSettled: () => setRemoving(null) })}>Its records leave the imported totals. What Relay charged is not affected.</Confirm>
        </div>
      )}
    </Loaded>
  );
}

const EMPTY = {
  sessions: { icon: Layers, title: "No sessions in this period", header: "X-Relay-Session-Id" },
  projects: { icon: FolderKanban, title: "No projects in this period", header: "X-Relay-Project" },
  "end-users": { icon: UserRound, title: "No end users in this period", header: "X-Relay-End-User" },
};

function Groups({ kind, range, onOpen }: { kind: keyof typeof EMPTY; range: string; onOpen: (name: string) => void }) {
  const query = useTeamQuery<Group[]>(kind === "sessions" ? `/sessions?range=${range}` : `/spend/${kind}?range=${range}`);
  const e = EMPTY[kind];
  const columns = kind === "sessions" ? SESSION : group(kind === "projects" ? "Project" : "End user");
  return (
    <Loaded query={query}>{(rows) => (
      <DataTable columns={columns} rows={rows} rowId={(r) => r.name} rowLabel={(r) => `Open ${r.name}, ${r.requests} requests`} onRowClick={(r) => onOpen(r.name)}
        empty={<EmptyState icon={e.icon} title={e.title}>Requests with the header <code>{e.header}</code> are grouped here.</EmptyState>} />
    )}</Loaded>
  );
}

/** What is open lives in the URL, so a terminal or a request can link here. */
export function SessionsPage() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const range = params.get("range") ?? "7d";
  const tab = params.get("tab") ?? "sessions";
  const selected = params.get("id");
  const set = (key: string, value: string | null) => {
    const next = new URLSearchParams(window.location.search);
    if (value) next.set(key, value);
    else next.delete(key);
    router.replace(`${pathname}?${next}`, { scroll: false });
  };
  const requestsOf = (key: string) => (value: string) => router.push(`/app/requests?${key}=${encodeURIComponent(value)}`);
  return (
    <>
      <PageHeader title="Sessions" description="Requests that belong together, and what each project and end user spent." actions={
        <Select aria-label="Period" value={range} onChange={(e) => set("range", e.target.value)}><option value="1h">Last hour</option><option value="24h">Last 24 hours</option><option value="7d">Last 7 days</option><option value="30d">Last 30 days</option></Select>
      } />
      <Tabs value={tab} onValueChange={(v) => set("tab", v)}>
        <TabsList className="max-w-full overflow-x-auto"><TabsTrigger value="sessions">Sessions</TabsTrigger><TabsTrigger value="projects">Projects</TabsTrigger><TabsTrigger value="end-users">End users</TabsTrigger><TabsTrigger value="imported">Imported</TabsTrigger></TabsList>
        <TabsContent value="sessions" className="pt-2"><Card><Groups kind="sessions" range={range} onOpen={(id) => set("id", id)} /></Card></TabsContent>
        <TabsContent value="projects" className="pt-2"><Card><Groups kind="projects" range={range} onOpen={requestsOf("project")} /></Card></TabsContent>
        <TabsContent value="end-users" className="pt-2"><Card><Groups kind="end-users" range={range} onOpen={requestsOf("end_user")} /></Card></TabsContent>
        <TabsContent value="imported" className="pt-2"><Card><CardHeader title="Imported usage" hint="Measured elsewhere. Kept apart from spending, budgets and limits." /><ImportedUsage range={range} /></Card></TabsContent>
      </Tabs>
      <Sheet open={!!selected} onOpenChange={(open) => !open && set("id", null)}>
        <SheetContent className="w-full gap-0 overflow-y-auto sm:max-w-xl">
          <SheetHeader><SheetTitle className="break-all">Session {selected}</SheetTitle><SheetDescription className="sr-only">Totals and requests in the order they happened</SheetDescription></SheetHeader>
          <div className="px-4 pb-8">{selected && <SessionView key={selected} id={selected} />}</div>
        </SheetContent>
      </Sheet>
    </>
  );
}
