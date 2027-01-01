"use client";

import type { ColumnDef } from "@tanstack/react-table";
import { FlaskConical, Plus, Star } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Card, Confirm, Definition, EmptyState, Field, Loaded, Meter, Select, StatusBadge } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Textarea } from "@/components/ui/textarea";
import type { PromptSummary } from "@/features/prompts";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { count, dateTime, duration, label, money, percent, plural } from "@/lib/format";
import { parseCases } from "@/lib/prompts";
import type { Provider } from "@/types/api";

interface Experiment {
  id: string; name: string; status: string; stop_reason: string | null; versions: number[]; models: string[];
  prompt: { id: string; name: string }; budget_micro: number; estimated_micro: number; cost_micro: number;
  calls: number; done: number; keep_outputs: boolean; content_expires_at: string; content_deleted_at: string | null; created_at: string;
}
interface Detail extends Experiment {
  groups: {
    version: number; model: string; calls: number; done: number; successful: number; success_interval: [number, number] | null;
    latency_ms: number | null; cost_micro: number; output_tokens: number; schema_checked: number; schema_valid: number;
    schema_interval: [number, number] | null; rated: number; rating: number | null;
  }[];
}
interface Result {
  position: number; case_position: number; repetition: number; version: number; model: string; status: string; error_code: string | null;
  request_id: string | null; latency_ms: number | null; cost_micro: number; schema_ok: boolean | null; output: string | null;
  rating: number | null; variables: Record<string, unknown> | null;
}

const active = (status?: string) => status === "queued" || status === "running";

function toggle<T>(list: T[], v: T): T[] {
  return list.includes(v) ? list.filter((x) => x !== v) : [...list, v];
}

function Prepare({ prompts, open, onOpenChange, onPrepared }: { prompts: PromptSummary[]; open: boolean; onOpenChange: (open: boolean) => void; onPrepared: (id: string) => void }) {
  const usable = prompts.filter((p) => p.latest_version > 0 && !p.archived);
  const providers = useTeamQuery<Provider[]>("/providers", { enabled: open });
  const models = providers.data?.filter((p) => p.enabled).flatMap((p) => p.models.filter((m) => m.enabled && m.kind === "chat" && m.price).map((m) => `${p.slug}/${m.upstream_id}`)) ?? [];
  const [promptId, setPromptId] = useState("");
  const [name, setName] = useState("");
  const [versions, setVersions] = useState<number[]>([]);
  const [chosen, setChosen] = useState<string[]>([]);
  const [text, setText] = useState("");
  const [schema, setSchema] = useState("");
  const [maxTokens, setMaxTokens] = useState("300");
  const [repetitions, setRepetitions] = useState("1");
  const [budget, setBudget] = useState("1.00");
  const [keep, setKeep] = useState(false);
  const [days, setDays] = useState("7");
  const prompt = usable.find((p) => p.id === promptId) ?? usable[0];
  const { cases, error } = parseCases(text);
  let parsed: unknown = null;
  let schemaError: string | undefined;
  try { parsed = schema.trim() ? JSON.parse(schema) : null; } catch { schemaError = "Not valid JSON"; }
  const picked = versions.length ? versions : prompt ? [prompt.latest_version] : [];
  const calls = picked.length * chosen.length * cases.length * Number(repetitions);
  const prepare = useTeamMutation<void, Detail>({
    path: "/experiments", refresh: ["/experiments"],
    body: () => ({ name, prompt_id: prompt!.id, versions: picked, models: chosen, cases, repetitions: Number(repetitions), max_tokens: Number(maxTokens), json_schema: parsed, budget_usd: budget, keep_outputs: keep, retention_days: Number(days) }),
  });
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-xl">
        <DialogHeader><DialogTitle>New experiment</DialogTitle><DialogDescription>Each version answers each case with each model. You see the estimated cost before anything is sent.</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={async (e) => {
          e.preventDefault();
          const made = await prepare.mutateAsync().catch(() => null);
          if (made) { onOpenChange(false); onPrepared(made.id); }
        }}>
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Name">{(p) => <Input {...p} required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
            <Field label="Prompt">{(p) => <Select {...p} className="w-full" value={prompt?.id ?? ""} onChange={(e) => { setPromptId(e.target.value); setVersions([]); }}>{usable.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}</Select>}</Field>
          </div>
          <fieldset><legend className="text-sm font-medium">Versions, up to 4</legend><div className="mt-2 flex flex-wrap gap-3">{Array.from({ length: Math.min(12, prompt?.latest_version ?? 0) }, (_, i) => prompt!.latest_version - i).map((v) => <label key={v} className="flex items-center gap-1.5 text-sm"><input type="checkbox" className="size-4 accent-(--primary)" checked={picked.includes(v)} onChange={() => setVersions(toggle(picked, v))} />{v}</label>)}</div></fieldset>
          <fieldset><legend className="text-sm font-medium">Models, up to 6</legend><p className="text-xs text-muted-foreground">Only the chosen model answers. A failure is a result, not a reason to ask another one.</p><div className="mt-2 max-h-36 space-y-1.5 overflow-y-auto rounded-md border p-2.5">{models.map((m) => <label key={m} className="flex items-center gap-2 font-mono text-xs"><input type="checkbox" className="size-3.5 accent-(--primary)" checked={chosen.includes(m)} onChange={() => setChosen(toggle(chosen, m))} />{m}</label>)}</div></fieldset>
          <Field label="Cases" error={error} hint="One JSON object with the variables per line, up to 200. Use made-up data where you can.">{(p) => <Textarea {...p} required className="font-mono text-xs md:text-xs" placeholder={'{"question": "How do I reset my password?"}'} value={text} onChange={(e) => setText(e.target.value)} />}</Field>
          <Field label="Check answers against a JSON Schema" error={schemaError} hint="Optional">{(p) => <Textarea {...p} className="font-mono text-xs md:text-xs" value={schema} onChange={(e) => setSchema(e.target.value)} />}</Field>
          <div className="grid grid-cols-3 gap-4">
            <Field label="Max tokens">{(p) => <Input {...p} type="number" min={1} max={100000} required value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} />}</Field>
            <Field label="Repetitions">{(p) => <Input {...p} type="number" min={1} max={5} required value={repetitions} onChange={(e) => setRepetitions(e.target.value)} />}</Field>
            <Field label="Budget in $">{(p) => <Input {...p} inputMode="decimal" pattern="\d+(\.\d{1,6})?" required value={budget} onChange={(e) => setBudget(e.target.value)} />}</Field>
          </div>
          <label className="flex items-start gap-2 text-sm"><input type="checkbox" className="mt-0.5 size-4 accent-(--primary)" checked={keep} onChange={(e) => setKeep(e.target.checked)} /><span>Keep the answers, to read and rate them</span></label>
          <Field label="Delete cases and answers after" hint="Numbers and ratings stay.">{(p) => <Select {...p} value={days} onChange={(e) => setDays(e.target.value)}><option value="1">1 day</option><option value="7">7 days</option><option value="30">30 days</option></Select>}</Field>
          <DialogFooter className="items-center"><span className="text-xs text-muted-foreground">{plural(calls, "call")} of at most 1,000</span><Button disabled={prepare.isPending || !calls || calls > 1000 || !!error || !!schemaError}>Estimate cost</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function Rating({ experiment, result: r }: { experiment: string; result: Result }) {
  const rate = useTeamMutation<number | null>({ method: "PUT", path: `/experiments/${experiment}/results/${r.position}/rating`, body: (rating) => ({ rating }), refresh: [`/experiments/${experiment}`] });
  return (
    <span className="flex" role="group" aria-label={`Rating of answer ${r.position + 1}`}>
      {[1, 2, 3, 4, 5].map((n) => <button key={n} type="button" className="p-0.5" aria-pressed={r.rating === n} aria-label={`${n} of 5`} disabled={rate.isPending} onClick={() => rate.mutate(r.rating === n ? null : n)}><Star className={n <= (r.rating ?? 0) ? "size-4 fill-current text-warning" : "size-4 text-muted-foreground"} /></button>)}
    </span>
  );
}

function Answers({ id, done, running }: { id: string; done: number; running: boolean }) {
  const { team } = useTeam();
  const settled = (r: Result) => r.status !== "waiting" && r.status !== "running";
  // The progress is read apart from this list, so the list has to catch up with it.
  const query = useTeamQuery<Result[]>(`/experiments/${id}/results`, { refetchInterval: (q) => (running || (q.state.data?.filter(settled).length ?? 0) < done ? 2000 : false) });
  return (
    <Loaded query={query}>{(rows) => (
      <div className="border-t pt-4">
        <div className="flex items-center justify-between"><h3 className="text-sm font-medium">Calls</h3><Button asChild size="sm" variant="outline"><a href={`/api/teams/${team.id}/experiments/${id}/results.csv`} download>Export CSV</a></Button></div>
        <ol className="mt-2 divide-y" aria-label="Calls">{rows.slice(0, 200).map((r) => (
          <li key={r.position} className="space-y-1 py-3 text-sm">
            <p className="flex flex-wrap items-center gap-2"><StatusBadge status={r.status} /><span className="font-mono text-xs break-all">version {r.version}, {r.model}</span>{r.request_id && <Link className="ml-auto text-xs text-primary hover:underline" href={`/app/requests?id=${r.request_id}`}>Inspect</Link>}</p>
            <p className="text-xs text-muted-foreground">{[`Case ${r.case_position + 1}`, duration(r.latency_ms), money(r.cost_micro), r.schema_ok != null && (r.schema_ok ? "fits the schema" : "does not fit the schema"), r.error_code && label(r.error_code).toLowerCase()].filter(Boolean).join(" · ")}</p>
            {r.variables && <details className="text-xs"><summary className="cursor-pointer text-muted-foreground">Variables</summary><pre className="mt-1 break-words whitespace-pre-wrap">{JSON.stringify(r.variables, null, 2)}</pre></details>}
            {r.output && <><p className="max-h-60 overflow-y-auto rounded-md border p-3 break-words whitespace-pre-wrap" tabIndex={0} aria-label={`Answer ${r.position + 1}`}>{r.output}</p><Rating experiment={id} result={r} /></>}
          </li>
        ))}</ol>
        {rows.length > 200 && <p className="py-3 text-xs text-muted-foreground">The first 200 of {count(rows.length)}. The export has all of them.</p>}
      </div>
    )}</Loaded>
  );
}

function View({ id, onOpen }: { id: string; onOpen: (id: string | null) => void }) {
  const { can } = useTeam();
  const use = can("use_playground");
  const [starting, setStarting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const query = useTeamQuery<Detail>(`/experiments/${id}`, { refetchInterval: (q) => (active(q.state.data?.status) ? 3000 : false) });
  const act = useTeamMutation<"start" | "cancel">({ path: (what) => `/experiments/${id}/${what}`, success: (what) => (what === "start" ? "Experiment started" : "Experiment cancelled"), refresh: ["/experiments"] });
  const repeat = useTeamMutation<void, Detail>({ path: `/experiments/${id}/repeat`, refresh: ["/experiments"] });
  const remove = useTeamMutation({ method: "DELETE", path: `/experiments/${id}`, success: "Experiment deleted", refresh: ["/experiments?"] });
  return (
    <Loaded query={query}>{(e) => (
      <div className="space-y-5">
        <div className="flex flex-wrap items-center gap-2"><StatusBadge status={e.status} />{e.stop_reason && <span className="text-sm">{label(e.stop_reason)}</span>}<span className="text-xs text-muted-foreground">{e.done} of {e.calls} calls</span></div>
        <Meter percent={e.calls ? (100 * e.done) / e.calls : 0} />
        <Definition items={[
          ["Prompt", <Link key="p" className="text-primary hover:underline" href={`/app/prompts?id=${e.prompt.id}`}>{e.prompt.name}</Link>],
          ["Cost at most, estimated", money(e.estimated_micro)], ["Budget", money(e.budget_micro)], ["Spent", money(e.cost_micro)],
          ["Cases and answers", e.content_deleted_at ? "Deleted" : `Deleted after ${dateTime(e.content_expires_at)}`],
        ]} />
        {e.status === "ready" && e.estimated_micro > e.budget_micro && <p className="rounded-md border p-3 text-sm">The estimate is above the budget. The experiment stops when the next call might exceed it, and keeps what it has.</p>}
        {use && <div className="flex flex-wrap gap-2">
          {e.status === "ready" && <Button size="sm" onClick={() => setStarting(true)}>Start</Button>}
          {(active(e.status) || e.status === "ready") && <Button size="sm" variant="outline" disabled={act.isPending} onClick={() => act.mutate("cancel")}>Cancel</Button>}
          {!e.content_deleted_at && !active(e.status) && e.status !== "ready" && <Button size="sm" variant="outline" disabled={repeat.isPending} onClick={() => repeat.mutate(undefined, { onSuccess: (made) => onOpen(made.id) })}>Repeat</Button>}
          {!active(e.status) && <Button size="sm" variant="ghost" disabled={remove.isPending} onClick={() => setDeleting(true)}>Delete</Button>}
        </div>}
        <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Results by version and model">
          <table className="w-full text-sm">
            <thead className="text-left text-xs text-muted-foreground"><tr>{["Version and model", "Answered", "Time", "Cost", "Schema", "Rating"].map((h) => <th key={h} className="pr-4 pb-2 font-normal">{h}</th>)}</tr></thead>
            <tbody>{e.groups.map((g) => (
              <tr key={`${g.version} ${g.model}`} className="border-t align-top tabular-nums">
                <td className="py-2 pr-4">{g.version} <span className="block font-mono text-xs break-all text-muted-foreground">{g.model}</span></td>
                <td className="py-2 pr-4">{g.successful} of {g.done}{g.success_interval && <span className="block text-xs text-muted-foreground">{percent(g.success_interval[0], 0)} to {percent(g.success_interval[1], 0)}</span>}</td>
                <td className="py-2 pr-4">{duration(g.latency_ms)}</td>
                <td className="py-2 pr-4">{money(g.cost_micro)}</td>
                <td className="py-2 pr-4">{g.schema_checked ? `${g.schema_valid} of ${g.schema_checked}` : "–"}</td>
                <td className="py-2">{g.rating == null ? "–" : `${g.rating.toFixed(1)} (${g.rated})`}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
        <p className="text-xs text-muted-foreground">Ranges are 95% intervals. With few cases they are wide, and then the order of the versions may be chance.</p>
        {use && e.status !== "ready" && <Answers id={id} done={e.done} running={active(e.status)} />}
        <Confirm open={deleting} onOpenChange={setDeleting} title="Delete this experiment?" action="Delete" pending={remove.isPending} onConfirm={() => remove.mutate(undefined, { onSuccess: () => onOpen(null), onSettled: () => setDeleting(false) })}>Its cases, answers and ratings are deleted. Charges stay in the ledger.</Confirm>
        <Confirm open={starting} onOpenChange={setStarting} title={`Send ${plural(e.calls, "request")}?`} action="Start experiment" pending={act.isPending} onConfirm={() => act.mutate("start", { onSettled: () => setStarting(false) })}>They cost {money(e.estimated_micro)} at most by estimate, and stop at {money(e.budget_micro)}. They count against the team&apos;s limits and budgets.</Confirm>
      </div>
    )}</Loaded>
  );
}

const COLUMNS: ColumnDef<Experiment, unknown>[] = [
  { accessorKey: "name", header: "Name", cell: ({ row }) => <span className="font-medium">{row.original.name}</span> },
  { id: "prompt", header: "Prompt", enableSorting: false, cell: ({ row: { original: e } }) => `${e.prompt.name}, version${e.versions.length > 1 ? "s" : ""} ${e.versions.join(", ")}` },
  { accessorKey: "status", header: "Status", cell: ({ row }) => <StatusBadge status={row.original.status} /> },
  { id: "done", header: "Calls", enableSorting: false, meta: { align: "right" }, cell: ({ row: { original: e } }) => `${e.done} of ${e.calls}` },
  { accessorKey: "cost_micro", header: "Cost", meta: { align: "right" }, cell: ({ row }) => money(row.original.cost_micro) },
  { accessorKey: "created_at", header: "Created", cell: ({ row }) => <span className="text-muted-foreground tabular-nums">{dateTime(row.original.created_at)}</span> },
];

export function Experiments({ prompts }: { prompts: PromptSummary[] }) {
  const { can } = useTeam();
  const params = useSearchParams();
  const router = useRouter();
  const [preparing, setPreparing] = useState(false);
  const query = useTeamQuery<Experiment[]>("/experiments?", { refetchInterval: (q) => (q.state.data?.some((e) => active(e.status)) ? 3000 : false) });
  const selected = params.get("experiment");
  const open = (id: string | null) => router.replace(`/app/prompts?tab=experiments${id ? `&experiment=${id}` : ""}`, { scroll: false });
  const ready = prompts.some((p) => p.latest_version > 0 && !p.archived);
  const button = can("use_playground") && ready && <Button size="sm" onClick={() => setPreparing(true)}><Plus /> New experiment</Button>;
  return (
    <>
      <div className="mb-2 flex justify-end">{button}</div>
      <Card><Loaded query={query}>{(rows) => <DataTable columns={COLUMNS} rows={rows} rowId={(e) => e.id} rowLabel={(e) => `Open ${e.name}`} onRowClick={(e) => open(e.id)} empty={<EmptyState icon={FlaskConical} title="No experiments yet">{ready ? "Compare versions of a prompt on the same cases." : "Publish a version of a prompt first."}</EmptyState>} />}</Loaded></Card>
      <Prepare prompts={prompts} open={preparing} onOpenChange={setPreparing} onPrepared={open} />
      <Sheet open={!!selected} onOpenChange={(value) => !value && open(null)}>
        <SheetContent className="w-full gap-0 overflow-y-auto sm:max-w-2xl">
          <SheetHeader><SheetTitle>{query.data?.find((e) => e.id === selected)?.name ?? "Experiment"}</SheetTitle><SheetDescription className="sr-only">Estimate, progress and results</SheetDescription></SheetHeader>
          <div className="px-4 pb-8">{selected && <View key={selected} id={selected} onOpen={open} />}</div>
        </SheetContent>
      </Sheet>
    </>
  );
}
