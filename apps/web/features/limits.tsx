"use client";

import { Gauge, Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { Card, CardHeader, Confirm, EmptyState, Field, Loaded, Meter, PageHeader, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Rejections } from "@/features/quota-rejections";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { count } from "@/lib/format";
import type { ApiKey, RateLimit } from "@/types/api";

function LimitDialog({ limit, taken, onClose }: { limit: RateLimit | null; taken: RateLimit[]; onClose: () => void }) {
  const text = (v: number | null | undefined) => (v == null ? "" : String(v));
  const [scope, setScope] = useState(limit?.api_key_id ?? "");
  const [form, setForm] = useState({ rpm: text(limit?.rpm), tpm: text(limit?.tpm), rpm_burst: text(limit?.rpm_burst), tpm_burst: text(limit?.tpm_burst) });
  const keys = useTeamQuery<ApiKey[]>("/keys", { enabled: !limit });
  const save = useTeamMutation({
    method: "PUT", path: "/rate-limits", refresh: ["/rate-limits"], success: "Rate limit saved",
    body: () => ({ api_key_id: scope || null, ...Object.fromEntries(Object.entries(form).map(([k, v]) => [k, v ? Number(v) : null])) }),
  });
  const field = (key: keyof typeof form, name: string, hint: string) => <Field label={name} hint={hint}>{(p) => <Input {...p} type="number" min={1} value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })} />}</Field>;
  const used = new Set(taken.map((t) => t.api_key_id ?? ""));
  const free = keys.data?.filter((k) => k.status === "active" && !used.has(k.id)) ?? [];
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader><DialogTitle>{limit ? "Edit rate limit" : "Add rate limit"}</DialogTitle><DialogDescription>Limits refill continuously. A burst lets short spikes through at the start.</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); save.mutate(undefined, { onSuccess: onClose }); }}>
          {limit ? <p className="text-sm">Applies to: {limit.api_key_name ?? "the whole team"}</p> : (
            <Field label="Applies to">{(p) => <Select {...p} required className="w-full" value={scope} onChange={(e) => setScope(e.target.value)}>{!used.has("") && <option value="">The whole team</option>}{used.has("") && <option value="" disabled>Choose a key</option>}{free.map((k) => <option key={k.id} value={k.id}>Key: {k.name}</option>)}</Select>}</Field>
          )}
          <div className="grid grid-cols-2 gap-3">
            {field("rpm", "Requests per minute", "Empty: unlimited")}{field("rpm_burst", "Request burst", "Empty: same as the rate")}
            {field("tpm", "Tokens per minute", "Empty: unlimited")}{field("tpm_burst", "Token burst", "Empty: same as the rate")}
          </div>
          <DialogFooter><Button type="submit" disabled={save.isPending || (!form.rpm && !form.tpm) || (!limit && !scope && used.has(""))}>Save limit</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function Usage({ name, usage }: { name: string; usage: RateLimit["requests"] }) {
  if (!usage) return <div><p className="text-sm">{name}</p><p className="text-sm text-muted-foreground">Unlimited</p></div>;
  return (
    <div>
      <p className="mb-2 flex justify-between text-sm"><span>{name}</span><span className="text-muted-foreground tabular-nums">{count(usage.per_minute)} per minute</span></p>
      <Meter percent={100 - (usage.available / usage.burst) * 100} />
      <p className="mt-1.5 text-xs text-muted-foreground tabular-nums">{count(Math.floor(usage.available))} of {count(usage.burst)} available now</p>
    </div>
  );
}

export function LimitsPage() {
  const { can } = useTeam();
  const manage = can("manage_config");
  const limits = useTeamQuery<RateLimit[]>("/rate-limits", { refetchInterval: 2_000 });
  const [editing, setEditing] = useState<RateLimit | "new" | null>(null);
  const [deleting, setDeleting] = useState<RateLimit | null>(null);
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/rate-limits/${id}`, success: "Rate limit removed", refresh: ["/rate-limits"] });
  const add = manage && <Button size="sm" onClick={() => setEditing("new")}><Plus /> Add limit</Button>;
  return (
    <>
      <PageHeader title="Rate limits" description="Shared by all gateway workers. A request has to pass the team limit and the limit of its key." actions={add} />
      <div className="space-y-4">
        <Loaded query={limits}>{(items) => items.length === 0 ? <Card><EmptyState icon={Gauge} title="No limits set" action={add}>Requests are only bound by what the providers allow.</EmptyState></Card> : (
          <div className="grid gap-4 md:grid-cols-2">{items.map((l) => (
            <Card key={l.id}>
              <CardHeader title={l.api_key_name ?? "Whole team"} hint={l.api_key_name ? "API key" : undefined} actions={manage && <>
                <Button variant="ghost" size="icon-sm" aria-label={`Edit limit for ${l.api_key_name ?? "the team"}`} onClick={() => setEditing(l)}><Pencil /></Button>
                <Button variant="ghost" size="icon-sm" aria-label={`Remove limit for ${l.api_key_name ?? "the team"}`} onClick={() => setDeleting(l)}><Trash2 /></Button>
              </>} />
              <div className="space-y-5 px-4 pt-1 pb-4"><Usage name="Requests" usage={l.requests} /><Usage name="Tokens" usage={l.tokens} /></div>
            </Card>
          ))}</div>
        )}</Loaded>
        <Rejections path="/rate-limits/rejections" title="Requests rejected by a rate limit" empty="No request has been rejected." />
      </div>
      {editing && <LimitDialog key={editing === "new" ? "new" : editing.id} limit={editing === "new" ? null : editing} taken={limits.data ?? []} onClose={() => setEditing(null)} />}
      <Confirm open={!!deleting} onOpenChange={(o) => !o && setDeleting(null)} title="Remove this rate limit?" action="Remove limit" pending={remove.isPending} onConfirm={() => remove.mutate(deleting!.id, { onSettled: () => setDeleting(null) })}>Requests from {deleting?.api_key_name ?? "the team"} are no longer slowed down by it.</Confirm>
    </>
  );
}
