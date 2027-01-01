"use client";

import { useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, KeyRound, Server, Trash2, Zap } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Card, CardHeader, Confirm, Definition, EmptyState, Field, Loaded, PageHeader, Select, SimulatedBadge, StatusBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ModelsTab } from "@/features/providers/models";
import { DiagnosisBadge, Mark, REFRESH } from "@/features/providers/shared";
import { CheckSteps, OptionFields } from "@/features/providers/wizard";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, count, dateTime, duration, label, money, percent } from "@/lib/format";
import type { Auth, CheckReport, Diagnostics, Incident, PresetList, Provider, ProviderActivity } from "@/types/api";

const missingKey = (p: Provider) => p.needs_credential && !p.credential_hint;

function CredentialDialog({ provider, onClose }: { provider: Provider; onClose: () => void }) {
  const [key, setKey] = useState("");
  const save = useTeamMutation({ method: "PUT", path: `/providers/${provider.id}/credential`, body: () => ({ api_key: key }), success: "Credential saved", refresh: REFRESH });
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}><DialogContent className="sm:max-w-md">
      <DialogHeader><DialogTitle>{provider.credential_hint ? "Replace" : "Add"} {provider.name} key</DialogTitle><DialogDescription>Stored encrypted. It is never shown again, not even to you.</DialogDescription></DialogHeader>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); save.mutate(undefined, { onSuccess: onClose }); }}>
        <Field label="Provider API key">{(p) => <Input {...p} type="password" autoComplete="off" required minLength={8} value={key} onChange={(e) => setKey(e.target.value)} />}</Field>
        <DialogFooter><Button type="submit" disabled={save.isPending}>Save key</Button></DialogFooter>
      </form>
    </DialogContent></Dialog>
  );
}

function TestConnection({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const test = useTeamMutation<void, CheckReport>({ path: `/providers/${provider.id}/test`, refresh: ["/providers"] });
  const r = test.data;
  return (
    <Card>
      <CardHeader title="Connection" hint="Free: it lists models and never generates tokens" actions={can("manage_config") && <Button size="sm" variant="outline" disabled={test.isPending || missingKey(provider)} onClick={() => test.mutate()}><Zap /> {test.isPending ? "Testing" : "Test connection"}</Button>} />
      <div className="space-y-3 px-4 pb-4" aria-live="polite">
        {r ? <><CheckSteps report={r} />{r.status === "healthy" ? <p className="text-sm">Answered in {duration(r.latency_ms)}.</p> : <p role="alert" className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-sm">{r.remedy}</p>}</>
          : <Definition items={[["Status", <DiagnosisBadge key="d" status={provider.diagnosis.status} />], ["Last check", provider.last_check ? `${ago(provider.last_check)}: ${provider.last_check_message || "no message"}` : "Never"], ["Checked every", provider.health_interval_seconds ? duration(provider.health_interval_seconds * 1000) : "As set by the operator"]]} />}
      </div>
    </Card>
  );
}

function Incidents({ provider }: { provider: Provider }) {
  const query = useTeamQuery<Incident[]>(`/providers/${provider.id}/incidents`);
  return (
    <Card><CardHeader title="Health and circuit changes" />
      <Loaded query={query}>{(rows) => rows.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">None recorded.</p> : (
        <ul className="max-h-80 divide-y overflow-y-auto border-t text-sm" tabIndex={0} aria-label="Models">{rows.map((i) => <li key={i.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2.5"><span className="w-36 text-muted-foreground tabular-nums">{dateTime(i.created_at)}</span><StatusBadge status={i.to} text={i.kind === "circuit" ? `Circuit ${label(i.to).toLowerCase()}` : label(i.to)} /><span className="min-w-0 flex-1 break-words text-muted-foreground">{i.message}</span></li>)}</ul>
      )}</Loaded>
    </Card>
  );
}

function Overview({ provider: p, onTab }: { provider: Provider; onTab: (t: string) => void }) {
  const failing = p.diagnosis.remedy && p.enabled;
  const stats: [string, string][] = [["Attempts", count(p.requests_24h)], ["Success rate", percent(p.error_rate_24h == null ? null : 1 - p.error_rate_24h)], ["Median latency", duration(p.p50_latency_ms_24h)], ["P95 latency", duration(p.p95_latency_ms_24h)], ["Cost", money(p.cost_micro_24h)]];
  const on = p.models.filter((m) => m.enabled);
  return (
    <div className="space-y-4">
      {(failing || missingKey(p)) && <div role="status" className="flex items-start gap-2.5 rounded-lg border border-warning/30 bg-warning/5 px-4 py-3 text-sm"><AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden /><div className="min-w-0"><p className="break-words">{p.diagnosis.message}</p><p className="text-muted-foreground">{p.diagnosis.remedy}</p></div></div>}
      <Card><CardHeader title="Last 24 hours" hint={p.requests_24h > 0 && p.requests_24h < 20 ? "Few attempts, so rates and percentiles are rough" : "Every attempt, including retries and fallbacks"} />
        <dl className="grid grid-cols-2 gap-4 px-4 pb-4 sm:grid-cols-5">{stats.map(([k, v]) => <div key={k}><dt className="text-xs text-muted-foreground">{k}</dt><dd className="mt-0.5 text-lg font-medium tabular-nums">{v}</dd></div>)}</dl>
      </Card>
      <div className="grid gap-4 lg:grid-cols-2">
        <TestConnection provider={p} />
        <Card><CardHeader title="Models" actions={<Button size="xs" variant="ghost" onClick={() => onTab("models")}>Manage</Button>} />
          <div className="px-4 pb-4"><Definition items={[["Enabled", count(on.length)], ["Configured", count(p.models.length)], ["Offered by the provider", p.simulated ? "–" : p.discovery.discovered_at ? count(p.discovery.available) : "Not refreshed yet"], ["Without a price", count(on.filter((m) => !m.price).length)], ["Last refresh", p.simulated ? "–" : ago(p.discovery.discovered_at)], ["Circuit", <StatusBadge key="b" status={p.breaker} />]]} /></div>
        </Card>
      </div>
      <Incidents provider={p} />
    </div>
  );
}

const AUTH: Record<Auth, string> = { bearer: "Bearer token", "api-key": "api-key header", "x-api-key": "x-api-key header", "x-goog-api-key": "x-goog-api-key header", none: "No key" };
const LIMITS = [
  ["priority", "Priority", "Lower is tried first", 0, 10_000], ["weight", "Weight", "Share in weighted round robin", 0, 1000],
  ["timeout_ms", "Attempt timeout (ms)", "", 100, 300_000], ["max_concurrency", "Parallel requests", "Across all workers", 1, 10_000],
  ["breaker_threshold", "Failures to open circuit", "In a row", 1, 1000], ["breaker_open_ms", "Circuit stays open (ms)", "Before the next probe", 1000, 3_600_000],
  ["breaker_probes", "Probes to close circuit", "Successful in a row", 1, 20],
] as const;
/** Empty means that the policy or the operator decides. */
const OPTIONAL = [
  ["rpm", "Requests per minute", "Your quota there. Beyond it the next model serves", 1, 100_000_000],
  ["tpm", "Tokens per minute", "The same, input and output together", 1, 2_000_000_000],
  ["max_retries", "Retries", "Empty: as set in the policy", 0, 5],
  ["health_interval_seconds", "Health check every (seconds)", "Empty: as set by the operator", 30, 3600],
  ["discovery_interval_minutes", "Refresh models every (minutes)", "Empty: only by hand", 60, 43_200],
] as const;

function Settings({ provider: p }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const presets = useTeamQuery<PresetList>("/providers/presets", { staleTime: Infinity });
  const preset = presets.data?.presets.find((x) => x.id === p.preset);
  const initial = {
    name: p.name, base_url: p.base_url ?? "", auth: p.auth, options: p.options, connect_timeout_ms: p.connect_timeout_ms,
    ...Object.fromEntries(LIMITS.map(([k]) => [k, String(p[k])])), ...Object.fromEntries(OPTIONAL.map(([k]) => [k, p[k] == null ? "" : String(p[k])])),
  } as Record<string, unknown> & { name: string; base_url: string; auth: Auth; options: Provider["options"]; connect_timeout_ms: number };
  const [form, setForm] = useState(initial);
  const set = (change: Record<string, unknown>) => setForm({ ...form, ...change } as typeof initial);
  const changed = Object.keys(form).filter((k) => JSON.stringify(form[k]) !== JSON.stringify(initial[k]));
  const value = (k: string) => (LIMITS.some(([n]) => n === k) ? Number(form[k]) : OPTIONAL.some(([n]) => n === k) ? (form[k] === "" ? null : Number(form[k])) : form[k]);
  const save = useTeamMutation({ method: "PATCH", path: `/providers/${p.id}`, body: () => Object.fromEntries(changed.map((k) => [k, value(k)])), success: `${p.name} saved`, refresh: REFRESH });
  const number = ([k, name, hint, min, max]: readonly [string, string, string, number, number], required: boolean) => <Field key={k} label={name} hint={hint}>{(f) => <Input {...f} type="number" required={required} min={min} max={max} disabled={!manage} value={String(form[k])} onChange={(e) => set({ [k]: e.target.value })} />}</Field>;
  return (
    <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
      <Card>
        <div className="space-y-6 p-4">
          <section className="space-y-4"><h2 className="text-sm font-medium">Endpoint</h2>
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Display name">{(f) => <Input {...f} required maxLength={80} disabled={!manage} value={form.name} onChange={(e) => set({ name: e.target.value })} />}</Field>
              {(preset?.auth.length ?? 0) > 1 && <Field label="Sign-in">{(f) => <Select {...f} className="w-full" disabled={!manage} value={form.auth} onChange={(e) => set({ auth: e.target.value })}>{preset!.auth.map((a) => <option key={a} value={a}>{AUTH[a]}</option>)}</Select>}</Field>}
            </div>
            {!p.simulated && <Field label="Base URL" hint={form.base_url !== initial.base_url && p.credential_hint ? "Changing the address removes the stored key, so that it cannot be sent somewhere else." : "Only hosts approved by the operator of this Relay are accepted."}>{(f) => <Input {...f} type="url" className="font-mono text-[13px]" required disabled={!manage} value={form.base_url} onChange={(e) => set({ base_url: e.target.value })} />}</Field>}
          </section>
          <section className="space-y-4 border-t pt-5"><h2 className="text-sm font-medium">Limits and retries</h2>
            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              {LIMITS.map((l) => number(l, true))}
              <Field label="Connection timeout">{(f) => <Select {...f} className="w-full" disabled={!manage} value={form.connect_timeout_ms} onChange={(e) => set({ connect_timeout_ms: Number(e.target.value) })}>{[1000, 2000, 5000, 10_000, 30_000].map((ms) => <option key={ms} value={ms}>{ms / 1000} s</option>)}</Select>}</Field>
              {OPTIONAL.filter(([k]) => !p.simulated || k !== "discovery_interval_minutes").map((l) => number(l, false))}
            </div>
          </section>
          {p.tunable && preset && <section className="space-y-4 border-t pt-5"><div><h2 className="text-sm font-medium">Compatibility</h2><p className="mt-1 text-xs text-muted-foreground">How this endpoint differs from the protocol.</p></div><OptionFields profile={preset.profile} value={form.options} disabled={!manage} onChange={(options) => set({ options })} /></section>}
        </div>
        {changed.length > 0 && <div className="flex gap-2 border-t p-3"><Button size="sm" type="submit" disabled={save.isPending}>Save changes</Button><Button size="sm" type="button" variant="ghost" onClick={() => setForm(initial)}>Discard</Button></div>}
      </Card>
    </form>
  );
}

function Configuration({ provider: p }: { provider: Provider }) {
  const { can, team } = useTeam();
  const manage = can("manage_config");
  const router = useRouter();
  const [credential, setCredential] = useState(false);
  const [confirm, setConfirm] = useState<"key" | "provider" | null>(null);
  const forget = useTeamMutation({ method: "DELETE", path: `/providers/${p.id}/credential`, success: "Credential removed", refresh: REFRESH });
  // This page would report a missing provider if the list were fetched before it is left.
  const client = useQueryClient();
  const remove = useTeamMutation({ method: "DELETE", path: `/providers/${p.id}`, success: `${p.name} deleted`, refresh: ["/routing", "/analytics"] });
  return (
    <div className="space-y-4">
      {p.needs_credential && <Card className="flex flex-wrap items-center justify-between gap-3 p-4"><div><h2 className="text-sm font-medium">API key</h2><p className="mt-0.5 text-sm text-muted-foreground">{p.credential_hint ? <>Stored encrypted, ending in <code className="text-xs">{p.credential_hint}</code></> : "None stored"}</p></div>{manage && <div className="flex gap-2"><Button size="sm" variant="outline" onClick={() => setCredential(true)}><KeyRound /> {p.credential_hint ? "Replace key" : "Add key"}</Button>{p.credential_hint && <Button size="sm" variant="ghost" onClick={() => setConfirm("key")}><Trash2 /> Remove key</Button>}</div>}</Card>}
      <Settings key={JSON.stringify([p.name, p.base_url, p.auth, p.options, p.connect_timeout_ms, ...LIMITS.map(([k]) => p[k]), ...OPTIONAL.map(([k]) => p[k])])} provider={p} />
      {manage && <Card className="flex flex-wrap items-center justify-between gap-3 p-4"><div><h2 className="text-sm font-medium">Delete this deployment</h2><p className="mt-0.5 text-sm text-muted-foreground">Its key and models go. Past requests and charges stay. Policies must stop using it first.</p></div><Button size="sm" variant="outline" onClick={() => setConfirm("provider")}><Trash2 /> Delete</Button></Card>}
      {credential && <CredentialDialog provider={p} onClose={() => setCredential(false)} />}
      <Confirm open={confirm === "key"} onOpenChange={() => setConfirm(null)} title={`Remove the ${p.name} key?`} action="Remove key" pending={forget.isPending} onConfirm={() => forget.mutate(undefined, { onSettled: () => setConfirm(null) })}>Relay can no longer call {p.name} for this team. Policies fall back to the remaining providers.</Confirm>
      <Confirm open={confirm === "provider"} onOpenChange={() => setConfirm(null)} title={`Delete ${p.name}?`} action="Delete deployment" pending={remove.isPending} onConfirm={() => remove.mutate(undefined, { onSuccess: () => { void client.invalidateQueries({ queryKey: ["team", team.id], refetchType: "none" }); router.push("/app/providers"); }, onSettled: () => setConfirm(null) })}>Requests that name {p.slug}/… fail from now on. This cannot be undone.</Confirm>
    </div>
  );
}

function DiagnosticsTab({ provider }: { provider: Provider }) {
  const query = useTeamQuery<Diagnostics>(`/providers/${provider.id}/diagnostics`);
  return (
    <div className="space-y-4">
      <TestConnection provider={provider} />
      <Loaded query={query}>{(d) => <>
        <Card><CardHeader title="Configuration" hint="Settings that will not work as they stand" />{d.warnings.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">Nothing to fix.</p> : <ul className="divide-y border-t text-sm">{d.warnings.map((w) => <li key={w.code} className="flex gap-2.5 px-4 py-3"><AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden /><div className="min-w-0"><p className="break-words">{w.message}</p><p className="text-muted-foreground">{w.fix}</p></div></li>)}</ul>}</Card>
        <Card><CardHeader title="Failures by kind" hint="Attempts of the last 7 days" />{d.error_kinds.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">No failed attempts.</p> : <ul className="divide-y border-t text-sm">{d.error_kinds.map((k) => <li key={k.kind} className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 px-4 py-3"><div className="min-w-0"><p>{label(k.kind)}</p>{k.remedy && <p className="text-xs text-muted-foreground">{k.remedy}</p>}</div><p className="text-xs text-muted-foreground tabular-nums">{count(k.count)}, last {ago(k.last_at)}</p></li>)}</ul>}</Card>
        {d.recent_errors.length > 0 && <Card><CardHeader title="Latest failed attempts" /><ul className="max-h-96 divide-y overflow-y-auto border-t text-sm" tabIndex={0} aria-label="Failed attempts">{d.recent_errors.map((e, i) => <li key={`${e.request_id}${i}`} className="px-4 py-2.5"><p className="flex flex-wrap gap-x-3 text-xs text-muted-foreground tabular-nums"><span>{dateTime(e.created_at)}</span><span>{e.model}</span>{e.http_status && <span>HTTP {e.http_status}</span>}<Link className="text-primary hover:underline" href={`/app/requests?id=${e.request_id}`}>Inspect</Link></p><p className="mt-0.5 break-words">{e.message}</p></li>)}</ul></Card>}
      </>}</Loaded>
    </div>
  );
}

const show = (v: unknown): string => (v == null ? "none" : typeof v === "object" ? JSON.stringify(v) : String(v));

function Activity({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const allowed = can("view_audit");
  const query = useTeamQuery<ProviderActivity[]>(`/providers/${provider.id}/activity`, { enabled: allowed });
  if (!allowed) return <Card><EmptyState icon={Server} title="Only administrators can see who changed a provider" /></Card>;
  return (
    <Card><CardHeader title="Changes to this deployment" hint="From the audit log" />
      <Loaded query={query}>{(rows) => rows.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">No changes recorded.</p> : <ul className="divide-y border-t text-sm">{rows.map((a) => (
        <li key={a.id} className="px-4 py-3"><p className="flex flex-wrap items-baseline justify-between gap-x-4"><span className="font-medium">{label(a.action.replaceAll(".", " "))}{a.target_id !== provider.slug && <span className="font-normal text-muted-foreground"> {a.target_id}</span>}</span><span className="text-xs text-muted-foreground tabular-nums">{a.actor || "Relay"}, {dateTime(a.created_at)}</span></p>
          {Object.keys(a.details).length > 0 && <p className="mt-1 font-mono text-xs break-all text-muted-foreground">{Object.entries(a.details).map(([k, v]) => `${k}: ${show(v)}`).join(", ")}</p>}</li>))}</ul>}</Loaded>
    </Card>
  );
}

const TABS = [["overview", "Overview"], ["models", "Models"], ["configuration", "Configuration"], ["diagnostics", "Diagnostics"], ["activity", "Activity"]] as const;

function Detail({ provider: p }: { provider: Provider }) {
  const { can } = useTeam();
  const router = useRouter();
  const pathname = usePathname();
  const wanted = useSearchParams().get("tab");
  const tab = TABS.some(([id]) => id === wanted) ? wanted! : "overview";
  const setTab = (t: string) => router.replace(`${pathname}?tab=${t}`, { scroll: false });
  const toggle = useTeamMutation<boolean>({ method: "PATCH", path: `/providers/${p.id}`, body: (enabled) => ({ enabled }), refresh: REFRESH });
  return (
    <>
      <header className="mb-5 flex flex-wrap items-start justify-between gap-4">
        <div className="flex min-w-0 items-start gap-3"><Mark preset={p.preset} className="size-11" /><div className="min-w-0"><h1 className="flex flex-wrap items-center gap-2 text-xl font-semibold tracking-tight">{p.name} <DiagnosisBadge status={p.diagnosis.status} />{p.simulated && <SimulatedBadge />}</h1><p className="mt-0.5 text-sm break-all text-muted-foreground"><span className="font-mono text-xs">{p.slug}</span>, {p.provider_name}{p.base_url && `, ${p.base_url}`}</p></div></div>
        <label className="flex items-center gap-2 text-sm">Enabled <Switch aria-label={`Enable ${p.name}`} checked={p.enabled} disabled={!can("manage_config") || toggle.isPending || (missingKey(p) && !p.enabled)} onCheckedChange={(v) => toggle.mutate(v)} /></label>
      </header>
      <Tabs value={tab} onValueChange={setTab}>
        <div className="-mx-1 mb-2 overflow-x-auto px-1 pb-1"><TabsList>{TABS.map(([id, name]) => <TabsTrigger key={id} value={id}>{name}</TabsTrigger>)}</TabsList></div>
        <TabsContent value="overview"><Overview provider={p} onTab={setTab} /></TabsContent>
        <TabsContent value="models"><ModelsTab provider={p} /></TabsContent>
        <TabsContent value="configuration"><Configuration provider={p} /></TabsContent>
        <TabsContent value="diagnostics"><DiagnosticsTab provider={p} /></TabsContent>
        <TabsContent value="activity"><Activity provider={p} /></TabsContent>
      </Tabs>
    </>
  );
}

export function ProviderDetailPage({ slug }: { slug: string }) {
  const providers = useTeamQuery<Provider[]>("/providers", { refetchInterval: 10_000 });
  return (
    <>
      <p className="mb-3 text-sm"><Link href="/app/providers" className="text-muted-foreground underline hover:text-foreground">Providers</Link><span className="text-muted-foreground"> / {slug}</span></p>
      <Loaded query={providers}>{(rows) => {
        const found = rows.find((p) => p.slug === slug);
        return found ? <Detail key={found.id} provider={found} /> : <><PageHeader title="Provider not found" /><Card><EmptyState icon={Server} title={`This team has no deployment named ${slug}`} action={<Button asChild size="sm" variant="outline"><Link href="/app/providers">All providers</Link></Button>} /></Card></>;
      }}</Loaded>
    </>
  );
}
