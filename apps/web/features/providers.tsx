"use client";

import { ChevronDown, KeyRound, Plus, Trash2, Zap } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { providerColor } from "@/components/charts";
import { Badge, Card, Confirm, Definition, Field, Loaded, PageHeader, Select, SimulatedBadge, StatusBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, count, dateTime, duration, label, percent, plural } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Incident, Model, Provider } from "@/types/api";

const REFRESH = ["/providers", "/analytics", "/routing"];
const CAPABILITIES = [
  ["supports_tools", "Tool calling", "Tools"], ["supports_tool_choice", "Forced tool choice", null],
  ["supports_json_mode", "JSON mode", "JSON"], ["supports_json_schema", "Structured outputs", "Schemas"],
  ["supports_streaming", "Streaming", null], ["supports_temperature", "Custom temperature", null], ["supports_stop", "Stop sequences", null],
] as const;
type Flag = (typeof CAPABILITIES)[number][0];

function CapabilityBoxes({ value, onChange }: { value: Record<Flag, boolean>; onChange: (flag: Flag, on: boolean) => void }) {
  return (
    <fieldset>
      <legend className="text-sm font-medium">Capabilities</legend>
      <p className="text-xs text-muted-foreground">Routing skips a model for requests that need something not ticked here. Tick only what the provider documents.</p>
      <div className="mt-2 grid gap-2 sm:grid-cols-2">{CAPABILITIES.map(([flag, name]) => <label key={flag} className="flex items-center gap-2 text-sm"><input type="checkbox" className="size-4 accent-(--primary)" checked={value[flag]} onChange={(e) => onChange(flag, e.target.checked)} />{name}</label>)}</div>
    </fieldset>
  );
}

function CapabilityDialog({ provider, model, onClose }: { provider: Provider; model: Model; onClose: () => void }) {
  const [flags, setFlags] = useState(() => Object.fromEntries(CAPABILITIES.map(([k]) => [k, model[k]])) as Record<Flag, boolean>);
  const save = useTeamMutation({ method: "PATCH", path: `/providers/${provider.id}/models/${model.id}`, body: () => flags, success: "Capabilities saved", refresh: REFRESH });
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}><DialogContent>
      <DialogHeader><DialogTitle>Capabilities of {model.display_name}</DialogTitle><DialogDescription>Takes effect on the next request.</DialogDescription></DialogHeader>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); save.mutate(undefined, { onSuccess: onClose }); }}>
        <CapabilityBoxes value={flags} onChange={(flag, on) => setFlags({ ...flags, [flag]: on })} />
        <DialogFooter><Button type="submit" disabled={save.isPending}>Save capabilities</Button></DialogFooter>
      </form>
    </DialogContent></Dialog>
  );
}

/** Microdollars per million tokens, as the dollar price people know. */
const price = (micro: number | null | undefined) => (micro == null ? "–" : `$${(micro / 1e6).toFixed(micro % 10_000 ? 4 : 2)}`);

const SETTINGS = [
  ["priority", "Priority", "Lower is tried first", 0, 10_000], ["weight", "Weight", "Share in weighted round robin", 0, 1000],
  ["timeout_ms", "Attempt timeout (ms)", "", 100, 300_000], ["max_concurrency", "Parallel requests", "Across all workers", 1, 10_000],
  ["breaker_threshold", "Failures to open circuit", "In a row", 1, 1000], ["breaker_open_ms", "Circuit stays open (ms)", "Before the next probe", 1000, 3_600_000],
  ["breaker_probes", "Probes to close circuit", "Successful in a row", 1, 20],
] as const;
type SettingKey = (typeof SETTINGS)[number][0];

function SettingsForm({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const initial = Object.fromEntries(SETTINGS.map(([k]) => [k, String(provider[k])])) as Record<SettingKey, string>;
  const [form, setForm] = useState(initial);
  const [url, setUrl] = useState(provider.base_url ?? "");
  const save = useTeamMutation({ method: "PATCH", path: `/providers/${provider.id}`, body: () => ({ ...Object.fromEntries(SETTINGS.map(([k]) => [k, Number(form[k])])), ...(provider.kind === "ollama" ? { base_url: url } : {}) }), success: `${provider.name} saved`, refresh: REFRESH });
  const changed = SETTINGS.some(([k]) => form[k] !== String(provider[k])) || (provider.kind === "ollama" && url !== (provider.base_url ?? ""));
  return (
    <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
      {provider.kind === "ollama" && <Field label="Ollama URL" hint="From inside Docker, use http://host.docker.internal:11434 and let Ollama listen on that interface.">{(p) => <Input {...p} type="url" required disabled={!manage} value={url} onChange={(e) => setUrl(e.target.value)} />}</Field>}
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">{SETTINGS.map(([k, name, hint, min, max]) => <Field key={k} label={name} hint={hint}>{(p) => <Input {...p} type="number" required min={min} max={max} disabled={!manage} value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} />}</Field>)}</div>
      {changed && <div className="flex gap-2"><Button size="sm" type="submit" disabled={save.isPending}>Save changes</Button><Button size="sm" type="button" variant="ghost" onClick={() => { setForm(initial); setUrl(provider.base_url ?? ""); }}>Discard</Button></div>}
    </form>
  );
}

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

function ModelDialog({ provider, onClose }: { provider: Provider; onClose: () => void }) {
  const [form, setForm] = useState({ upstream_id: "", display_name: "", context_window: "128000", max_output_tokens: "8192", input: provider.is_local ? "0" : "", output: provider.is_local ? "0" : "" });
  const available = useTeamQuery<{ models: string[] }>(`/providers/${provider.id}/available-models`, { enabled: provider.enabled || provider.is_local });
  const [kind, setKind] = useState<Model["kind"]>("chat");
  const [flags, setFlags] = useState<Record<Flag, boolean>>({ supports_tools: false, supports_tool_choice: false, supports_json_mode: false, supports_json_schema: false, supports_streaming: true, supports_temperature: true, supports_stop: true });
  const embedding = kind === "embedding";
  // Anthropic has no embeddings endpoint.
  const canEmbed = provider.kind !== "anthropic";
  const add = useTeamMutation({ path: `/providers/${provider.id}/models`, success: "Model added", refresh: REFRESH, body: () => ({ upstream_id: form.upstream_id, display_name: form.display_name || form.upstream_id, context_window: Number(form.context_window), kind, ...(embedding ? { max_output_tokens: 1 } : { max_output_tokens: Number(form.max_output_tokens), ...flags }), price: { input_usd_per_mtok: form.input, output_usd_per_mtok: embedding ? "0" : form.output } }) });
  const field = (k: keyof typeof form, name: string, type: string, extra: object = {}, hint?: string) => <Field label={name} hint={hint}>{(p) => <Input {...p} type={type} required {...extra} value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} />}</Field>;
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}><DialogContent>
      <DialogHeader><DialogTitle>Add a model to {provider.name}</DialogTitle><DialogDescription>The price decides budgets and cost routing. Take it from the provider&apos;s price list.</DialogDescription></DialogHeader>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); add.mutate(undefined, { onSuccess: onClose }); }}>
        {canEmbed && <Field label="Serves">{(p) => <Select {...p} className="w-full" value={kind} onChange={(e) => setKind(e.target.value as Model["kind"])}><option value="chat">Chat completions</option><option value="embedding">Embeddings</option></Select>}</Field>}
        {field("upstream_id", "Model ID", "text", { list: "known-models", maxLength: 120 }, available.data ? `${available.data.models.length} models reported by the provider` : available.error ? "The provider did not list its models; type the ID" : undefined)}
        <datalist id="known-models">{available.data?.models.map((m) => <option key={m} value={m} />)}</datalist>
        {field("display_name", "Display name", "text", { required: false, maxLength: 120 }, "Empty: same as the ID")}
        <div className="grid grid-cols-2 gap-3">
          {field("context_window", embedding ? "Max input (tokens)" : "Context window (tokens)", "number", { min: 1 })}{!embedding && field("max_output_tokens", "Max output (tokens)", "number", { min: 1 })}
          {field("input", "Input price (USD per 1M)", "number", { min: 0, step: "0.0001" })}{!embedding && field("output", "Output price (USD per 1M)", "number", { min: 0, step: "0.0001" })}
        </div>
        {!embedding && <CapabilityBoxes value={flags} onChange={(flag, on) => setFlags({ ...flags, [flag]: on })} />}
        <DialogFooter><Button type="submit" disabled={add.isPending}>Add model</Button></DialogFooter>
      </form>
    </DialogContent></Dialog>
  );
}

function PriceDialog({ provider, model, onClose }: { provider: Provider; model: Model; onClose: () => void }) {
  const usd = (v: number | null | undefined) => (v == null ? "" : String(v / 1e6));
  const p0 = model.price;
  const [form, setForm] = useState({ input: usd(p0?.input_micro_per_mtok), output: usd(p0?.output_micro_per_mtok), threshold: p0?.long_context_threshold ? String(p0.long_context_threshold) : "", longInput: usd(p0?.long_input_micro_per_mtok), longOutput: usd(p0?.long_output_micro_per_mtok) });
  const long = form.threshold !== "";
  const save = useTeamMutation({ path: `/providers/${provider.id}/models/${model.id}/prices`, success: "New price in effect", refresh: REFRESH, body: () => ({ input_usd_per_mtok: form.input, output_usd_per_mtok: form.output, ...(long ? { long_context_threshold: Number(form.threshold), long_input_usd_per_mtok: form.longInput, long_output_usd_per_mtok: form.longOutput } : {}) }) });
  const field = (k: keyof typeof form, name: string, extra: object = {}, hint?: string) => <Field label={name} hint={hint}>{(p) => <Input {...p} type="number" min={0} step="0.0001" required {...extra} value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} />}</Field>;
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}><DialogContent>
      <DialogHeader><DialogTitle>Price of {model.display_name}</DialogTitle><DialogDescription>Saved as version {(p0?.version ?? 0) + 1}. Past charges keep the price they were made at.</DialogDescription></DialogHeader>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); save.mutate(undefined, { onSuccess: onClose }); }}>
        <div className="grid grid-cols-2 gap-3">{field("input", "Input (USD per 1M)")}{field("output", "Output (USD per 1M)")}</div>
        {field("threshold", "Long-context threshold (tokens)", { required: false, step: 1, min: 1 }, "Leave empty if the provider has one price for all lengths")}
        {long && <div className="grid grid-cols-2 gap-3">{field("longInput", "Input above threshold")}{field("longOutput", "Output above threshold")}</div>}
        <DialogFooter><Button type="submit" disabled={save.isPending}>Save price</Button></DialogFooter>
      </form>
    </DialogContent></Dialog>
  );
}

function Models({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const [adding, setAdding] = useState(false);
  const [pricing, setPricing] = useState<Model | null>(null);
  const [editing, setEditing] = useState<Model | null>(null);
  const [removing, setRemoving] = useState<Model | null>(null);
  const toggle = useTeamMutation<{ id: string; enabled: boolean }>({ method: "PATCH", path: (v) => `/providers/${provider.id}/models/${v.id}`, body: ({ enabled }) => ({ enabled }), refresh: REFRESH });
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/providers/${provider.id}/models/${id}`, success: "Model removed", refresh: REFRESH });
  return (
    <div className="space-y-3">
      {provider.models.length === 0 ? <p className="text-sm text-muted-foreground">No models yet.</p> : (
        <ul className="divide-y rounded-md border">{provider.models.map((m) => (
          <li key={m.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 px-3 py-2.5 text-sm">
            <div className="min-w-0 flex-1 basis-52"><p className="font-medium">{m.display_name}</p><p className="truncate font-mono text-xs text-muted-foreground">{provider.slug}/{m.upstream_id}</p></div>
            <p className="text-xs text-muted-foreground tabular-nums">{count(m.context_window)} context<br />{price(m.price?.input_micro_per_mtok)} in, {price(m.price?.output_micro_per_mtok)} out per 1M</p>
            <span className="flex flex-wrap gap-1">{m.kind === "embedding" ? <Badge tone="info">Embeddings</Badge> : <>{CAPABILITIES.map(([flag, , short]) => short && m[flag] && <Badge key={flag} tone="info">{short}</Badge>)}{!m.supports_streaming && <Badge>No streaming</Badge>}{!m.supports_temperature && <Badge>No temperature</Badge>}{!m.supports_stop && <Badge>No stop</Badge>}</>}</span>
            {manage && <>{m.kind === "chat" && <Button size="xs" variant="ghost" aria-label={`Capabilities of ${m.display_name}`} onClick={() => setEditing(m)}>Capabilities</Button>}<Button size="xs" variant="ghost" onClick={() => setPricing(m)}>Price</Button><Button size="icon-xs" variant="ghost" aria-label={`Remove ${m.display_name}`} onClick={() => setRemoving(m)}><Trash2 /></Button></>}
            <Switch aria-label={`Enable ${m.display_name}`} checked={m.enabled} disabled={!manage || toggle.isPending} onCheckedChange={(enabled) => toggle.mutate({ id: m.id, enabled })} />
          </li>))}</ul>
      )}
      {manage && <Button size="sm" variant="outline" onClick={() => setAdding(true)}><Plus /> Add model</Button>}
      {adding && <ModelDialog provider={provider} onClose={() => setAdding(false)} />}
      {editing && <CapabilityDialog provider={provider} model={editing} onClose={() => setEditing(null)} />}
      {pricing && <PriceDialog provider={provider} model={pricing} onClose={() => setPricing(null)} />}
      <Confirm open={!!removing} onOpenChange={(o) => !o && setRemoving(null)} title={`Remove ${removing?.display_name}?`} action="Remove model" pending={remove.isPending} onConfirm={() => remove.mutate(removing!.id, { onSettled: () => setRemoving(null) })}>It also leaves every routing policy that lists it. Past requests stay in the logs.</Confirm>
    </div>
  );
}

function Incidents({ provider }: { provider: Provider }) {
  const query = useTeamQuery<Incident[]>(`/providers/${provider.id}/incidents`);
  return <Loaded query={query}>{(rows) => rows.length === 0 ? <p className="text-sm text-muted-foreground">No health or circuit changes recorded.</p> : (
    <ul className="max-h-72 divide-y overflow-y-auto rounded-md border text-sm">{rows.map((i) => (
      <li key={i.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-3 py-2"><span className="w-36 text-muted-foreground tabular-nums">{dateTime(i.created_at)}</span><StatusBadge status={i.to} text={`${i.kind === "circuit" ? "Circuit " : ""}${label(i.to).toLowerCase()}`} /><span className="min-w-0 flex-1 text-muted-foreground">{i.message}</span></li>))}</ul>
  )}</Loaded>;
}

function ProviderCard({ provider: p }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const [open, setOpen] = useState(false);
  const [credential, setCredential] = useState(false);
  const [removing, setRemoving] = useState(false);
  const toggle = useTeamMutation<boolean>({ method: "PATCH", path: `/providers/${p.id}`, body: (enabled) => ({ enabled }), refresh: REFRESH });
  const test = useTeamMutation<void, { ok: boolean; latency_ms: number; message: string }>({ path: `/providers/${p.id}/test`, refresh: ["/providers"] });
  const forget = useTeamMutation({ method: "DELETE", path: `/providers/${p.id}/credential`, success: "Credential removed", refresh: REFRESH });
  const missing = p.needs_credential && !p.credential_hint;
  return (
    <Card data-testid={`provider-${p.slug}`}>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-3 p-4">
        <span className="size-2.5 rounded-[3px]" style={{ background: providerColor(p.slug) }} aria-hidden />
        <div className="min-w-0 flex-1 basis-48"><h2 className="flex flex-wrap items-center gap-2 text-sm font-medium">{p.name}{p.simulated && <SimulatedBadge />}{p.is_local && !p.simulated && <Badge>Local</Badge>}</h2><p className="mt-0.5 font-mono text-xs text-muted-foreground">{p.slug}</p></div>
        <StatusBadge status={p.enabled ? p.status : "neutral"} text={p.enabled ? undefined : missing ? "Needs a key" : "Disabled"} />
        {p.enabled && <StatusBadge status={p.breaker} text={`Circuit ${label(p.breaker).toLowerCase()}`} />}
        <div className="flex items-center gap-2">
          {manage && p.needs_credential && <Button size="sm" variant="outline" onClick={() => setCredential(true)}><KeyRound /> {p.credential_hint ? "Replace key" : "Add key"}</Button>}
          {manage && <Button size="sm" variant="outline" disabled={test.isPending || missing} onClick={() => test.mutate(undefined, { onSuccess: (r) => (r.ok ? toast.success(`${p.name} answered in ${duration(r.latency_ms)}`) : toast.error(`${p.name}: ${r.message}`)) })}><Zap /> Test</Button>}
          <Switch aria-label={`Enable ${p.name}`} checked={p.enabled} disabled={!manage || toggle.isPending || (missing && !p.enabled)} onCheckedChange={(v) => toggle.mutate(v)} />
          <Button size="icon-sm" variant="ghost" aria-expanded={open} aria-label={`${open ? "Hide" : "Show"} details of ${p.name}`} onClick={() => setOpen(!open)}><ChevronDown className={cn("transition-transform", open && "rotate-180")} /></Button>
        </div>
      </div>
      {p.enabled && <p className="flex flex-wrap gap-x-5 gap-y-1 border-t px-4 py-2.5 text-xs text-muted-foreground tabular-nums"><span>{count(p.requests_24h)} attempts in 24h</span><span>{percent(p.error_rate_24h)} failed</span><span>{duration(p.avg_latency_ms_24h)} average</span><span>{plural(p.models.filter((m) => m.enabled).length, "model")}</span><span>{p.last_check ? `Checked ${ago(p.last_check)}` : "Not checked yet"}{p.last_check_message && `: ${p.last_check_message}`}</span></p>}
      {open && (
        <div className="border-t p-4"><Tabs defaultValue="models">
          <TabsList><TabsTrigger value="models">Models</TabsTrigger><TabsTrigger value="settings">Settings</TabsTrigger><TabsTrigger value="incidents">Incidents</TabsTrigger></TabsList>
          <TabsContent value="models" className="pt-3"><Models provider={p} /></TabsContent>
          <TabsContent value="settings" className="space-y-5 pt-3"><SettingsForm key={JSON.stringify(SETTINGS.map(([k]) => p[k]))} provider={p} />{p.credential_hint && <div className="flex items-center justify-between border-t pt-4"><Definition items={[["Stored key", <code key="k">{p.credential_hint}</code>]]} />{manage && <Button size="sm" variant="ghost" onClick={() => setRemoving(true)}><Trash2 /> Remove key</Button>}</div>}</TabsContent>
          <TabsContent value="incidents" className="pt-3"><Incidents provider={p} /></TabsContent>
        </Tabs></div>
      )}
      {credential && <CredentialDialog provider={p} onClose={() => setCredential(false)} />}
      <Confirm open={removing} onOpenChange={setRemoving} title={`Remove the ${p.name} key?`} action="Remove key" pending={forget.isPending} onConfirm={() => forget.mutate(undefined, { onSettled: () => setRemoving(false) })}>Relay can no longer call {p.name} for this team. Policies fall back to the remaining providers.</Confirm>
    </Card>
  );
}

export function ProvidersPage() {
  const providers = useTeamQuery<Provider[]>("/providers", { refetchInterval: 10_000 });
  return (<><PageHeader title="Providers" description="Where Relay can send requests. Testing a connection is free: it never generates tokens." /><Loaded query={providers}>{(rows) => <div className="space-y-3">{[...rows].sort((a, b) => Number(b.enabled) - Number(a.enabled) || a.priority - b.priority).map((p) => <ProviderCard key={p.id} provider={p} />)}</div>}</Loaded></>);
}
