"use client";

import { Pencil, Plus, Trash2, Wallet } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { SmallBars } from "@/components/charts";
import { Badge, Card, CardHeader, Confirm, Definition, EmptyState, Field, Loaded, Meter, PageHeader, Select, StatusBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Rejections } from "@/features/quota-rejections";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, dateTime, label, money } from "@/lib/format";
import type { ApiKey, Budget } from "@/types/api";

/** "50, 80" -> [50, 80]; null when any entry is not a percentage between 1 and 100. */
export function parsePercents(text: string): number[] | null {
  const parts = text.split(",").map((s) => s.trim()).filter(Boolean);
  const values = parts.map(Number);
  return values.length <= 5 && values.every((v) => Number.isInteger(v) && v >= 1 && v <= 100) ? values : null;
}

/** Who can spend in a project's name once it has a budget. */
function boundHint(keys: ApiKey[] | undefined, project: string) {
  const bound = keys?.filter((k) => k.status === "active" && k.project === project).length ?? 0;
  const rule = "Only keys made for the project may use its name from then on.";
  if (!project || !keys) return rule;
  return `${rule} ${bound === 0 ? "No active key is made for it yet." : `${bound} active key${bound > 1 ? "s are" : " is"}.`}`;
}

function BudgetDialog({ budget, open, onOpenChange }: { budget: Budget | null; open: boolean; onOpenChange: (open: boolean) => void }) {
  const [name, setName] = useState(budget?.name ?? "");
  const [period, setPeriod] = useState(budget?.period ?? "monthly");
  const [limit, setLimit] = useState(budget ? String(budget.limit_micro / 1e6) : "");
  const [scope, setScope] = useState(""); // a key's id, or "project"
  const [project, setProject] = useState("");
  const [perUser, setPerUser] = useState(false);
  const [warn, setWarn] = useState(budget?.warn_percents.join(", ") ?? "80");
  const [hard, setHard] = useState(budget?.hard_limit ?? true);
  const keys = useTeamQuery<ApiKey[]>("/keys", { enabled: open && !budget });
  const percents = parsePercents(warn);
  const save = useTeamMutation({
    method: budget ? "PATCH" : "POST", path: budget ? `/budgets/${budget.id}` : "/budgets", refresh: ["/budgets", "/analytics"], success: "Budget saved",
    // The amount goes out as typed text: no floating point between the form and the ledger.
    body: () => ({ name, limit_usd: limit, warn_percents: percents, hard_limit: hard, ...(budget ? {} : { period, api_key_id: scope && scope !== "project" ? scope : null, project: scope === "project" ? project : null, per_end_user: perUser }) }),
  });
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader><DialogTitle>{budget ? `Edit ${budget.name}` : "Create budget"}</DialogTitle><DialogDescription>Relay reserves the highest possible cost before each call, so parallel requests cannot overspend together.</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); if (percents) save.mutate(undefined, { onSuccess: () => onOpenChange(false) }); }}>
          <Field label="Name">{(p) => <Input {...p} required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
          <div className="grid grid-cols-2 gap-3">
            <Field label="Limit (USD)">{(p) => <Input {...p} type="number" required min="0.000001" step="0.000001" value={limit} onChange={(e) => setLimit(e.target.value)} />}</Field>
            <Field label="Period" hint="Resets at midnight UTC.">{(p) => <Select {...p} className="w-full" disabled={!!budget} value={period} onChange={(e) => setPeriod(e.target.value as Budget["period"])}><option value="daily">Daily</option><option value="monthly">Monthly</option></Select>}</Field>
          </div>
          {!budget && <Field label="Applies to">{(p) => <Select {...p} className="w-full" value={scope} onChange={(e) => setScope(e.target.value)}><option value="">The whole team</option><option value="project">A project</option>{keys.data?.filter((k) => k.status === "active").map((k) => <option key={k.id} value={k.id}>Key: {k.name}</option>)}</Select>}</Field>}
          {!budget && scope === "project" && <Field label="Project" hint={boundHint(keys.data, project)}>{(p) => <Input {...p} required maxLength={60} pattern="[A-Za-z0-9][A-Za-z0-9._:\-]*" value={project} onChange={(e) => setProject(e.target.value)} />}</Field>}
          {!budget && <div className="flex items-center justify-between gap-4"><div><Label htmlFor="per-user">For each end user</Label><p className="mt-1 text-xs text-muted-foreground">Each may spend up to the limit. Requests with an API key must then name the end user in X-Relay-End-User, or they are refused.</p></div><Switch id="per-user" checked={perUser} onCheckedChange={setPerUser} /></div>}
          <Field label="Warn at (%)" hint="Up to five values, separated by commas." error={percents ? undefined : "Enter whole numbers from 1 to 100, separated by commas"}>{(p) => <Input {...p} value={warn} onChange={(e) => setWarn(e.target.value)} />}</Field>
          <div className="flex items-center justify-between gap-4"><div><Label htmlFor="hard">Block requests at the limit</Label><p className="mt-1 text-xs text-muted-foreground">Off: only alert, and let requests through.</p></div><Switch id="hard" checked={hard} onCheckedChange={setHard} /></div>
          <DialogFooter><Button type="submit" disabled={save.isPending || !percents}>Save budget</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function BudgetCard({ budget: b, onEdit, onDelete }: { budget: Budget; onEdit: () => void; onDelete: () => void }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const history = useTeamQuery<{ period_start: string; spent_micro: number; limit_micro: number }[]>(`/budgets/${b.id}/history`);
  const toggle = useTeamMutation<boolean>({ method: "PATCH", path: `/budgets/${b.id}`, body: (enabled) => ({ enabled }), refresh: ["/budgets"] });
  const day = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { timeZone: "UTC", ...(b.period === "daily" ? { day: "2-digit", month: "short" } : { month: "short", year: "2-digit" }) });
  return (
    <Card>
      <CardHeader title={<span className="flex flex-wrap items-center gap-2">{b.name}<Badge>{label(b.period)}</Badge>{!b.hard_limit && <Badge tone="warn">Alert only</Badge>}</span>}
        hint={[b.api_key_name ? `Key: ${b.api_key_name}` : b.project ? `Project: ${b.project}` : "Whole team", b.per_end_user && "for each end user"].filter(Boolean).join(", ")}
        actions={manage && <>
          <Switch aria-label={`Enforce ${b.name}`} checked={b.enabled} disabled={toggle.isPending} onCheckedChange={(v) => toggle.mutate(v)} />
          <Button variant="ghost" size="icon-sm" aria-label={`Edit ${b.name}`} onClick={onEdit}><Pencil /></Button>
          <Button variant="ghost" size="icon-sm" aria-label={`Delete ${b.name}`} onClick={onDelete}><Trash2 /></Button>
        </>} />
      <div className="space-y-4 px-4 pt-1 pb-4">
        <div>
          {b.per_end_user && <p className="mb-2 text-xs text-muted-foreground">{b.end_users === 0 ? "No end user has spent anything in this period." : <>{b.end_users} end user{b.end_users > 1 && "s"} so far. Shown is who spent most: <code>{b.end_user}</code></>}</p>}
          <p className="mb-2 text-sm"><span className="text-xl font-semibold tracking-tight">{money(b.spent_micro)}</span> <span className="text-muted-foreground">of {money(b.limit_micro)}</span></p>
          <Meter percent={b.used_percent} reserved={(b.reserved_micro / b.limit_micro) * 100} />
        </div>
        <Definition items={[["Remaining", money(b.remaining_micro)], ["Reserved by running requests", money(b.reserved_micro)], ["Charged without confirmation", money(b.unconfirmed_micro)], ["Resets", ago(b.period_end)]]} />
        {history.data && history.data.length > 0 && <SmallBars name="Spent" data={history.data.map((h) => ({ label: day(h.period_start), value: h.spent_micro }))} format={money} />}
      </div>
    </Card>
  );
}

interface Unconfirmed { id: string; request_id: string; provider: string; model: string; cost_micro: number; cost_status: string; created_at: string }

export function BudgetsPage() {
  const { can } = useTeam();
  const params = useSearchParams();
  const router = useRouter();
  const budgets = useTeamQuery<Budget[]>("/budgets", { refetchInterval: 10_000 });
  const unconfirmed = useTeamQuery<Unconfirmed[]>("/budgets/unconfirmed");
  const [editing, setEditing] = useState<Budget | "new" | null>(null);
  const [deleting, setDeleting] = useState<Budget | null>(null);
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/budgets/${id}`, success: "Budget deleted", refresh: ["/budgets", "/analytics"] });
  const manage = can("manage_config");
  const current = editing ?? (manage && params.get("create") === "1" ? "new" : null);
  const create = manage && <Button size="sm" onClick={() => setEditing("new")}><Plus /> Create budget</Button>;
  return (
    <>
      <PageHeader title="Budgets" description="Every request must fit in all budgets that apply to it. Cached answers are free." actions={create} />
      <div className="space-y-4">
        <Loaded query={budgets}>{(items) => items.length === 0 ? <Card><EmptyState icon={Wallet} title="No budgets yet" action={create}>Without a budget, spending is recorded but not limited.</EmptyState></Card> : <div className="grid gap-4 lg:grid-cols-2">{items.map((b) => <BudgetCard key={b.id} budget={b} onEdit={() => setEditing(b)} onDelete={() => setDeleting(b)} />)}</div>}</Loaded>
        <Rejections path="/budgets/rejections" title="Requests rejected by a budget" empty="No request has been rejected." />
        <Card>
          <CardHeader title="Charges without provider confirmation" hint="After a timeout or lost connection the provider may have done the work, so Relay charges an estimate or the full reservation." />
          <Loaded query={unconfirmed}>{(rows) => rows.length === 0 ? <p className="px-4 pb-5 text-sm text-muted-foreground">All charges are confirmed.</p> : (
            <ul className="divide-y pb-1 text-sm">{rows.slice(0, 20).map((u) => (
              <li key={u.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2">
                <Link href={`/app/requests?id=${u.request_id}`} className="text-muted-foreground tabular-nums hover:underline">{dateTime(u.created_at)}</Link>
                <span className="min-w-0 flex-1 truncate font-mono text-xs">{u.provider}/{u.model}</span><StatusBadge status={u.cost_status} /><span className="w-24 text-right tabular-nums">{money(u.cost_micro)}</span>
              </li>))}</ul>
          )}</Loaded>
        </Card>
      </div>
      {current && <BudgetDialog key={current === "new" ? "new" : current.id} budget={current === "new" ? null : current} open onOpenChange={(o) => { if (!o) { setEditing(null); if (params.get("create")) router.replace("/app/budgets"); } }} />}
      <Confirm open={!!deleting} onOpenChange={(o) => !o && setDeleting(null)} title={`Delete ${deleting?.name}?`} action="Delete budget" pending={remove.isPending} onConfirm={() => remove.mutate(deleting!.id, { onSettled: () => setDeleting(null) })}>Its limit stops applying at once. Recorded spending stays in the ledger.</Confirm>
    </>
  );
}
