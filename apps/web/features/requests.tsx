"use client";

import type { ColumnDef, SortingState } from "@tanstack/react-table";
import { useInfiniteQuery } from "@tanstack/react-query";
import { Download, ScrollText, Search, X } from "lucide-react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";

import { Badge, Card, EmptyState, ErrorState, PageHeader, Rows, Select, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { RangePicker } from "@/components/range-picker";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Switch } from "@/components/ui/switch";
import { RequestDetailView } from "@/features/trace";
import { useRange } from "@/hooks/use-range";
import { useTeam, useTeamQuery } from "@/hooks/use-session";
import { api } from "@/lib/api";
import { count, dateTime, duration, money } from "@/lib/format";
import type { RequestRow } from "@/types/api";

interface Page { items: RequestRow[]; next_cursor: string | null }

const COLUMNS: ColumnDef<RequestRow, unknown>[] = [
  { accessorKey: "created_at", header: "Time", cell: ({ row }) => <span className="text-muted-foreground tabular-nums">{dateTime(row.original.created_at)}</span> },
  { id: "status", header: "Status", enableSorting: false, cell: ({ row }) => <StatusBadge status={row.original.status} /> },
  { id: "requested", header: "Requested", enableSorting: false, cell: ({ row }) => <span className="font-mono text-xs">{row.original.requested_model}</span> },
  {
    id: "served", header: "Answered by", enableSorting: false,
    cell: ({ row: { original: r } }) => (
      <span className="flex items-center gap-1.5 font-mono text-xs">
        {r.provider ? `${r.provider}/${r.model}` : "–"}
        {r.fallback_count > 0 && <Badge tone="info">Fallback</Badge>}
        {r.cache_status === "hit" && <Badge tone="good">Cache</Badge>}
      </span>
    ),
  },
  { accessorKey: "latency_ms", header: "Latency", meta: { align: "right" }, cell: ({ row }) => duration(row.original.latency_ms) },
  { id: "ttft", header: "First token", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => (row.original.stream ? duration(row.original.ttft_ms) : "–") },
  { id: "tokens", header: "Tokens", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => count(row.original.input_tokens + row.original.output_tokens) },
  { accessorKey: "cost_micro", header: "Cost", meta: { align: "right" }, cell: ({ row }) => money(row.original.cost_micro) },
  { id: "attempts", header: "Attempts", enableSorting: false, meta: { align: "right" }, cell: ({ row }) => row.original.attempt_count },
  { id: "key", header: "Key", enableSorting: false, cell: ({ row }) => <span className="block max-w-36 truncate text-muted-foreground">{row.original.api_key_name ?? row.original.source}</span> },
];

/** Filters live in the URL. An absent parameter means "any". */
function useFilters() {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const set = (changes: Record<string, string | null>) => {
    const next = new URLSearchParams(window.location.search);
    for (const [k, v] of Object.entries(changes)) {
      if (v) next.set(k, v);
      else next.delete(k);
    }
    router.replace(`${pathname}?${next}`, { scroll: false });
  };
  return { params, set };
}

const FILTERS = ["status", "provider", "model", "cache", "fallback", "session_id", "project", "end_user", "prompt_id", "prompt_version"] as const;
// Set by links from other pages. Shown, so that nobody wonders where the other requests went.
const LABELS = [["session_id", "Session"], ["project", "Project"], ["end_user", "End user"], ["prompt_version", "Prompt version"]] as const;

const SPANS: Record<string, number> = { "15m": 900, "1h": 3600, "24h": 86_400, "7d": 604_800, "30d": 2_592_000 };

export function RequestsPage() {
  const { team } = useTeam();
  const range = useRange("7d");
  const { params, set } = useFilters();
  const [auto, setAuto] = useState(false);
  const search = params.get("search") ?? "";
  const [text, setText] = useState(search);
  const selected = params.get("id");
  const sort = params.get("sort") ?? "created_at";
  const order = params.get("order") ?? "desc";
  const facets = useTeamQuery<{ providers: string[]; models: string[] }>("/requests/facets");

  useEffect(() => {
    if (text === search) return;
    const timer = setTimeout(() => set({ search: text.trim() || null }), 300);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only typing restarts the timer
  }, [text]);

  const filters = useMemo(() => {
    const q = new URLSearchParams();
    for (const key of FILTERS) if (params.get(key)) q.set(key, params.get(key)!);
    if (search) q.set("search", search);
    return q.toString();
  }, [params, search]);

  /** Resolved per fetch, so "last hour" keeps moving on refresh. */
  const windowQuery = () => {
    const q = new URLSearchParams(filters);
    if (range.range === "custom") {
      if (range.start) q.set("start", range.start);
      if (range.end) q.set("end", range.end);
    } else q.set("start", new Date(Date.now() - SPANS[range.range]! * 1000).toISOString());
    return q;
  };

  const list = useInfiniteQuery({
    queryKey: ["team", team.id, "/requests", range.query, filters, sort, order],
    queryFn: ({ pageParam, signal }) => {
      const q = windowQuery();
      q.set("sort", sort);
      q.set("order", order);
      q.set("limit", "50");
      if (pageParam) q.set("cursor", pageParam);
      return api<Page>(`/teams/${team.id}/requests?${q}`, { signal });
    },
    initialPageParam: "",
    getNextPageParam: (page) => page.next_cursor,
    refetchInterval: auto ? 5_000 : false,
  });
  const rows = list.data?.pages.flatMap((p) => p.items) ?? [];
  const filtered = filters !== "";
  const sorting: SortingState = [{ id: sort, desc: order === "desc" }];

  return (
    <>
      <PageHeader title="Request logs" actions={
        <>
          <RangePicker value={range} />
          <Button variant="outline" size="sm" onClick={() => { window.location.assign(new URL(`/api/teams/${team.id}/requests/export.csv?${windowQuery()}`, window.location.origin)); }}><Download /> Export CSV</Button>
        </>
      } />
      <Card>
        <div className="flex flex-wrap items-center gap-2 border-b p-3">
          <div className="relative w-full sm:w-64">
            <Search className="absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden />
            <Input type="search" aria-label="Search requests" placeholder="Request ID, trace ID, model, error" className="h-8 pl-8" value={text} onChange={(e) => setText(e.target.value)} />
          </div>
          <Select aria-label="Status" value={params.get("status") ?? ""} onChange={(e) => set({ status: e.target.value })}>
            <option value="">Any status</option><option value="success">Success</option><option value="error">Error</option><option value="interrupted">Interrupted</option><option value="rate_limited">Rate limited</option><option value="budget_rejected">Budget rejected</option><option value="rejected">Rejected</option><option value="cancelled">Cancelled</option>
          </Select>
          <Select aria-label="Provider" value={params.get("provider") ?? ""} onChange={(e) => set({ provider: e.target.value })}>
            <option value="">Any provider</option>{facets.data?.providers.map((p) => <option key={p}>{p}</option>)}
          </Select>
          <Select aria-label="Model" value={params.get("model") ?? ""} onChange={(e) => set({ model: e.target.value })}>
            <option value="">Any model</option>{facets.data?.models.map((m) => <option key={m}>{m}</option>)}
          </Select>
          <Select aria-label="Routing" value={params.get("fallback") === "true" ? "fallback" : params.get("cache") === "hit" ? "hit" : ""} onChange={(e) => set({ fallback: e.target.value === "fallback" ? "true" : null, cache: e.target.value === "hit" ? "hit" : null })}>
            <option value="">Any route</option><option value="fallback">Used a fallback</option><option value="hit">Served from cache</option>
          </Select>
          {LABELS.map(([key, text]) => params.get(key) && <Badge key={key} tone="info"><span className="max-w-48 truncate">{text}: {params.get(key)}</span></Badge>)}
          {filtered && <Button variant="ghost" size="sm" onClick={() => { setText(""); set({ search: null, ...Object.fromEntries(FILTERS.map((f) => [f, null])) }); }}><X /> Clear</Button>}
          <span className="ml-auto flex items-center gap-2"><Label htmlFor="auto" className="text-xs text-muted-foreground">Auto-refresh</Label><Switch id="auto" checked={auto} onCheckedChange={setAuto} /></span>
        </div>
        {list.error && !list.data ? <ErrorState error={list.error} retry={() => list.refetch()} /> : list.isPending ? <Rows n={10} /> : (
          <DataTable columns={COLUMNS} rows={rows} rowId={(r) => r.id} rowLabel={(r) => `Open request to ${r.requested_model}, ${r.status}`} selected={selected} onRowClick={(r) => set({ id: r.id })}
            sorting={sorting} onSortingChange={([s]) => s && set({ sort: s.id, order: s.desc ? "desc" : "asc" })}
            empty={<EmptyState icon={ScrollText} title={filtered ? "No request matches these filters" : "No requests in this period"}>{!filtered && "Requests appear here as soon as they reach the gateway."}</EmptyState>} />
        )}
        {list.hasNextPage && <div className="border-t p-3 text-center"><Button variant="ghost" size="sm" disabled={list.isFetchingNextPage} onClick={() => list.fetchNextPage()}>{list.isFetchingNextPage ? "Loading" : "Load more"}</Button></div>}
      </Card>
      <Sheet open={!!selected} onOpenChange={(open) => !open && set({ id: null })}>
        <SheetContent className="w-full gap-0 overflow-y-auto sm:max-w-xl">
          <SheetHeader><SheetTitle>Request</SheetTitle><SheetDescription className="sr-only">Summary, routing decision, timeline and cost</SheetDescription></SheetHeader>
          <div className="px-4 pb-8">{selected && <RequestDetailView key={selected} path={`/requests/${selected}`} />}</div>
        </SheetContent>
      </Sheet>
    </>
  );
}
