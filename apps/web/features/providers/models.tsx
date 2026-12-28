"use client";

import { History, RefreshCw, Trash2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Badge, Card, CardHeader, Confirm, type Tone, Field, Loaded } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { CapabilityBadges, choiceFor, choiceProblems, type Choices, EMBEDDING_FLAGS, FLAGS, imageRuleText, ManualModel, modelBody, OfferFilters, OfferList, priceBody, type PriceDraft, PriceFields, priceProblem, PriceText, REFRESH, SourceTag } from "@/features/providers/shared";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, count, date, label, plural } from "@/lib/format";
import type { Capabilities, CheckReport, DiscoveryChanges, Effort, ListedOffer, Model, ModelState, Offer, Price, Provider } from "@/types/api";

const STATE: Record<ModelState, [string, Tone, string]> = {
  discovered: ["Discovered", "info", "Offered by the provider, not configured"],
  configured: ["Configured", "neutral", "Set up, but not enabled yet"],
  enabled: ["Enabled", "good", "Can be called"],
  disabled: ["Disabled", "neutral", "Turned off by an administrator"],
  unavailable: ["Unavailable", "bad", "The provider no longer lists it"],
  deprecated: ["Deprecated", "warn", "The provider is retiring it"],
};
/** A key limited to no model can name every one, past the policies of the aliases. */
function directly({ unrestricted_keys: all, named_keys: named }: Model) {
  const keys = (n: number) => `${n} key${n > 1 ? "s" : ""}`;
  if (!all && !named) return "No active key can call it directly, only through an alias.";
  return `Can be called directly by ${[all && `${keys(all)} without a model list`, named && `${keys(named)} that list${named > 1 ? "" : "s"} it`].filter(Boolean).join(" and ")}.`;
}

export function ModelStateBadge({ state }: { state: ModelState }) {
  const [text, tone, hint] = STATE[state];
  return <span title={hint}><Badge tone={tone}>{text}</Badge></span>;
}

const fieldName = (f: string) => [...FLAGS, ...EMBEDDING_FLAGS].find(([k]) => k === f)?.[1] ?? label(f);
const shownValue = (v: unknown) => (v === true ? "yes" : v === false ? "no" : v == null ? "unknown" : typeof v === "number" ? count(v) : typeof v === "object" ? (Array.isArray(v) ? v.join(", ") || "none" : JSON.stringify(v)) : String(v));
const EFFORTS: Effort[] = ["none", "low", "medium", "high", "xhigh", "max"];

const NUMBERS = [["context_window", "Context window (tokens)"], ["max_output_tokens", "Max output (tokens)"]] as const;

function ModelDialog({ provider, model, onClose }: { provider: Provider; model: Model; onClose: () => void }) {
  const embedding = model.kind === "embedding";
  const flags = embedding ? EMBEDDING_FLAGS : FLAGS;
  const numbers = embedding ? [["context_window", "Max input (tokens)"], ["embedding_dimensions", "Vector size"]] as const : NUMBERS;
  const [name, setName] = useState(model.display_name);
  const [stated, setStated] = useState<Partial<Capabilities>>({});
  const [reset, setReset] = useState<string[]>([]);
  const save = useTeamMutation({ method: "PATCH", path: `/providers/${provider.id}/models/${model.id}`, success: `${model.display_name} saved`, refresh: REFRESH, body: () => ({ ...(name !== model.display_name ? { display_name: name } : {}), ...stated, ...(reset.length ? { reset } : {}) }) });
  const state = (key: keyof Capabilities, value: Capabilities[keyof Capabilities] | undefined) => {
    setReset(reset.filter((r) => r !== key));
    const next = { ...stated };
    delete next[key];
    setStated(value === undefined || JSON.stringify(value) === JSON.stringify(model[key]) ? next : { ...next, [key]: value });
  };
  const source = (key: keyof Capabilities) => (reset.includes(key) ? <span className="text-[11px] text-info">Will go back to the best other source</span> : <>
    <SourceTag source={key in stated ? "admin" : model.capability_sources[key]?.source} />
    {model.capability_sources[key]?.source === "admin" && !(key in stated) && <button type="button" className="ml-1.5 text-[11px] text-primary hover:underline" onClick={() => setReset([...reset, key])} aria-label={`Stop overriding ${fieldName(key).toLowerCase()}`}>Undo</button>}
  </>);
  const efforts = stated.reasoning_efforts ?? model.reasoning_efforts;
  const changed = name !== model.display_name || Object.keys(stated).length > 0 || reset.length > 0;
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}><DialogContent className="max-h-[90vh] overflow-y-auto">
      <DialogHeader><DialogTitle>Edit {model.display_name}</DialogTitle><DialogDescription>Changes take effect on the next request and are recorded in the audit log.</DialogDescription></DialogHeader>
      <form className="space-y-5" onSubmit={(e) => { e.preventDefault(); save.mutate(undefined, { onSuccess: onClose }); }}>
        <Field label="Display name">{(p) => <Input {...p} required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
        <div className="grid gap-3 sm:grid-cols-2">{numbers.map(([key, text]) => <Field key={key} label={text} hint={source(key)}>{(p) => <Input {...p} type="number" min={1} value={String(stated[key] ?? model[key] ?? "")} onChange={(e) => state(key, e.target.value ? Number(e.target.value) : undefined)} />}</Field>)}</div>
        <fieldset>
          <legend className="text-sm font-medium">Capabilities</legend>
          <p className="text-xs text-muted-foreground">Relay refuses or reroutes requests that need something not ticked. The word next to each says how it is known.</p>
          <div className="mt-2.5 grid gap-2.5 sm:grid-cols-2">{flags.map(([flag, text]) => <div key={flag} className="flex items-start gap-2 text-sm"><input id={`cap-${flag}`} type="checkbox" className="mt-0.5 size-4 shrink-0 accent-(--primary)" checked={Boolean(stated[flag] ?? model[flag])} onChange={(e) => state(flag, e.target.checked)} /><span><label htmlFor={`cap-${flag}`}>{text}</label><span className="block leading-4">{source(flag)}</span></span></div>)}</div>
        </fieldset>
        {!embedding && <fieldset>
          <legend className="text-sm font-medium">Reasoning efforts</legend>
          <p className="text-xs text-muted-foreground">Values of <code>reasoning.effort</code> the model takes on the Responses API. {source("reasoning_efforts")}</p>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2 text-sm">{EFFORTS.map((e) => <label key={e} className="flex items-center gap-1.5"><input type="checkbox" className="size-4 accent-(--primary)" checked={efforts.includes(e)} onChange={(x) => state("reasoning_efforts", EFFORTS.filter((o) => (o === e ? x.target.checked : efforts.includes(o))))} />{e}</label>)}</div>
        </fieldset>}
        {!embedding && (stated.supports_vision ?? model.supports_vision) && <Field label="Most tokens per image" hint={<>{imageRuleText(stated.image_rule ?? model.image_rule)}. Budgets use it, so set it too high rather than too low. {source("image_rule")}</>}>
          {(p) => <Input {...p} type="number" min={1} max={1_000_000} className="sm:w-48" placeholder={model.image_rule ? "Keep the rule" : "Required"} value={stated.image_rule?.method === "fixed" ? stated.image_rule.tokens : ""} onChange={(e) => state("image_rule", e.target.value ? { method: "fixed", tokens: Number(e.target.value), basis: "bound" } : undefined)} />}
        </Field>}
        <DialogFooter><Button type="submit" disabled={!changed || save.isPending}>Save model</Button></DialogFooter>
      </form>
    </DialogContent></Dialog>
  );
}

const usd = (micro: number | null | undefined) => (micro == null ? "" : String(micro / 1e6));

function PriceDialog({ provider, model, onClose }: { provider: Provider; model: Model; onClose: () => void }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const embedding = model.kind === "embedding";
  const p0 = model.price;
  const history = useTeamQuery<(Price & { current: boolean })[]>(`/providers/${provider.id}/models/${model.id}/prices`);
  const [price, setPrice] = useState<PriceDraft>({ basis: p0?.basis === "maximum" || p0?.basis === "free" ? p0.basis : "custom", input: usd(p0?.input_micro_per_mtok), output: usd(p0?.output_micro_per_mtok), cached: usd(p0?.cached_input_micro_per_mtok) });
  const [long, setLong] = useState({ threshold: p0?.long_context_threshold ? String(p0.long_context_threshold) : "", input: usd(p0?.long_input_micro_per_mtok), output: usd(p0?.long_output_micro_per_mtok) });
  const [from, setFrom] = useState("");
  const problem = priceProblem(price, embedding);
  const paid = price.basis === "custom" || price.basis === "maximum";
  const save = useTeamMutation({
    path: `/providers/${provider.id}/models/${model.id}/prices`, success: from ? "Price scheduled" : "New price in effect", refresh: REFRESH,
    body: () => ({ ...priceBody(price, embedding), ...(paid && long.threshold ? { long_context_threshold: Number(long.threshold), long_input_usd_per_mtok: long.input, long_output_usd_per_mtok: long.output } : {}), ...(from ? { effective_from: new Date(from).toISOString() } : {}) }),
  });
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}><DialogContent className="max-h-[90vh] overflow-y-auto">
      <DialogHeader><DialogTitle>Price of {model.display_name}</DialogTitle><DialogDescription>Past charges keep the price they were made at.</DialogDescription></DialogHeader>
      {manage && <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); if (!problem) save.mutate(undefined, { onSuccess: onClose }); }}>
        <PriceFields value={price} onChange={setPrice} embedding={embedding} none={false} />
        {paid && !embedding && <details open={!!long.threshold}><summary className="cursor-pointer text-sm">Different price for long prompts</summary><div className="mt-3 grid gap-3 sm:grid-cols-3">{([["threshold", "Above (tokens)", 1], ["input", "Input", "any"], ["output", "Output", "any"]] as const).map(([k, text, step]) => <Field key={k} label={text}>{(p) => <Input {...p} type="number" min={0} step={step} required={k !== "threshold" && !!long.threshold} value={long[k]} onChange={(e) => setLong({ ...long, [k]: e.target.value })} />}</Field>)}</div></details>}
        <Field label="Starts" hint="Leave empty to start now.">{(p) => <Input {...p} type="datetime-local" className="sm:w-64" value={from} onChange={(e) => setFrom(e.target.value)} />}</Field>
        {problem && <p role="alert" className="text-sm text-destructive">{problem}</p>}
        <DialogFooter><Button type="submit" disabled={!!problem || save.isPending}>Save price</Button></DialogFooter>
      </form>}
      <section className="border-t pt-4"><h3 className="mb-2 flex items-center gap-1.5 text-sm font-medium"><History className="size-3.5" aria-hidden /> History</h3>
        <Loaded query={history}>{(rows) => rows.length === 0 ? <p className="text-sm text-muted-foreground">No price has been set. Relay does not call a model whose cost it cannot bound.</p> : <ul className="max-h-48 divide-y overflow-y-auto text-xs">{rows.map((r) => <li key={r.version} className="py-2"><div className="flex flex-wrap items-center gap-2"><span className="text-muted-foreground">v{r.version}, from {date(r.effective_from)}</span>{r.current && <Badge tone="good">Current</Badge>}<PriceText price={r} embedding={embedding} /></div>{r.source && <p className="mt-0.5 break-all text-muted-foreground">{r.source}</p>}</li>)}</ul>}</Loaded>
      </section>
    </DialogContent></Dialog>
  );
}

function Configured({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const [editing, setEditing] = useState<Model | null>(null);
  const [pricing, setPricing] = useState<Model | null>(null);
  const [removing, setRemoving] = useState<Model | null>(null);
  const toggle = useTeamMutation<{ id: string; enabled: boolean }>({ method: "PATCH", path: (v) => `/providers/${provider.id}/models/${v.id}`, body: ({ enabled }) => ({ enabled }), refresh: REFRESH });
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/providers/${provider.id}/models/${id}`, success: "Model removed", refresh: REFRESH });
  return (
    <Card>
      <CardHeader title="Configured models" hint="These can be called by name and added to policies" />
      {provider.models.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">None yet. Choose some below.</p> : (
        <ul className="divide-y border-t">{provider.models.map((m) => (
          <li key={m.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 text-sm" data-testid={`model-${m.upstream_id}`}>
            <div className="min-w-0 flex-1 basis-56"><p className="flex flex-wrap items-center gap-2 font-medium">{m.display_name} <ModelStateBadge state={m.state} /></p><p className="truncate font-mono text-xs text-muted-foreground">{provider.slug}/{m.upstream_id}</p>{m.provider_model && <p className="truncate text-xs text-muted-foreground">Sent as {m.provider_model}</p>}{m.lifecycle_note && <p className="text-xs text-warning">{m.lifecycle_note}</p>}{m.enabled && <p className="text-xs text-muted-foreground">{directly(m)}</p>}</div>
            <div className="space-y-1 text-xs text-muted-foreground tabular-nums"><p>{count(m.context_window)} context</p><PriceText price={m.price} embedding={m.kind === "embedding"} />{m.next_price && <p>New price on {date(m.next_price.effective_from)}</p>}</div>
            <CapabilityBadges of={m} kind={m.kind} />
            <div className="flex items-center gap-1">
              {manage && <Button size="xs" variant="ghost" aria-label={`Edit ${m.display_name}`} onClick={() => setEditing(m)}>Edit</Button>}
              <Button size="xs" variant="ghost" aria-label={`Price of ${m.display_name}`} onClick={() => setPricing(m)}>Price</Button>
              {manage && <Button size="icon-xs" variant="ghost" aria-label={`Remove ${m.display_name}`} onClick={() => setRemoving(m)}><Trash2 /></Button>}
              <Switch className="ml-1" aria-label={`Enable ${m.display_name}`} checked={m.enabled} disabled={!manage || toggle.isPending} onCheckedChange={(enabled) => toggle.mutate({ id: m.id, enabled })} />
            </div>
          </li>))}</ul>
      )}
      {editing && <ModelDialog provider={provider} model={editing} onClose={() => setEditing(null)} />}
      {pricing && <PriceDialog provider={provider} model={pricing} onClose={() => setPricing(null)} />}
      <Confirm open={!!removing} onOpenChange={(o) => !o && setRemoving(null)} title={`Remove ${removing?.display_name}?`} action="Remove model" pending={remove.isPending} onConfirm={() => remove.mutate(removing!.id, { onSettled: () => setRemoving(null) })}>It also leaves every routing policy that lists it. Past requests stay in the logs.</Confirm>
    </Card>
  );
}

function Changes({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const query = useTeamQuery<DiscoveryChanges>(`/providers/${provider.id}/changes`);
  const apply = useTeamMutation<string[], { applied: unknown[] }>({ path: `/providers/${provider.id}/changes/apply`, body: (model_ids) => ({ model_ids }), refresh: REFRESH, success: "Changes accepted" });
  const c = query.data;
  if (!c || (!c.missing.length && !c.changed.length && !c.new.length)) return null;
  const affected = (policies: string[]) => policies.length > 0 && <span className="text-muted-foreground">Used by {policies.join(", ")}.</span>;
  const acceptable = c.changed.filter((m) => m.fields.some((f) => f.applies) || m.price?.applies);
  return (
    <Card data-testid="changes">
      <CardHeader title="What changed at the provider" hint="Nothing here has been applied" actions={manage && acceptable.length > 1 && <Button size="xs" variant="outline" disabled={apply.isPending} onClick={() => apply.mutate(acceptable.map((m) => m.id))}>Accept all</Button>} />
      <ul className="divide-y border-t text-sm">
        {c.missing.map((m) => <li key={`gone-${m.id}`} className="space-y-0.5 px-4 py-3"><p className="flex flex-wrap items-center gap-2"><span className="font-mono text-[13px]">{m.model}</span><ModelStateBadge state={m.state} /></p><p className="text-xs text-muted-foreground">{m.note} {m.impact}.</p></li>)}
        {c.changed.map((m) => (
          <li key={`changed-${m.id}`} className="flex flex-wrap items-start justify-between gap-3 px-4 py-3">
            <div className="min-w-0 space-y-1 text-xs"><p className="font-mono text-[13px]">{m.model}</p>
              {m.fields.map((f) => <p key={f.field}>{fieldName(f.field)}: {shownValue(f.current)} to <strong className="font-medium">{shownValue(f.proposed)}</strong>{!f.applies && <span className="text-muted-foreground"> (kept, because it was set here)</span>}{f.impact && <span className="text-warning"> {f.impact}</span>}</p>)}
              {m.price && <p className="flex flex-wrap items-center gap-1.5">Price: <PriceText price={m.price.current} /> to <PriceText price={m.price.proposed} />{!m.price.applies && <span className="text-muted-foreground">(kept, because it was set here)</span>}</p>}
              <p>{affected(m.policies)}</p></div>
            {manage && acceptable.includes(m) && <Button size="xs" variant="outline" disabled={apply.isPending} aria-label={`Accept changes to ${m.model}`} onClick={() => apply.mutate([m.id])}>Accept</Button>}
          </li>))}
        {c.new.length > 0 && <li className="px-4 py-3 text-xs"><span className="text-sm">{plural(c.new.length, "new model")}</span><p className="mt-0.5 break-words text-muted-foreground">{c.new.slice(0, 12).map((n) => n.id).join(", ")}{c.new.length > 12 && ` and ${c.new.length - 12} more`}. Import them below to use them.</p></li>}
      </ul>
    </Card>
  );
}

const PAGE = 50;
interface Page { total: number; discovered_at: string | null; models: ListedOffer[] }

function Available({ provider }: { provider: Provider }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  const [search, setSearch] = useState("");
  const [kind, setKind] = useState("");
  const [offset, setOffset] = useState(0);
  const [choices, setChoices] = useState<Choices>({});
  // Offers stay known after their page is left, because a selection can span pages.
  const [known, setKnown] = useState<Record<string, Offer>>({});
  const params = new URLSearchParams({ offset: String(offset), limit: String(PAGE), ...(search.trim() ? { search: search.trim() } : {}), ...(kind ? { kind } : {}) });
  const page = useTeamQuery<Page>(`/providers/${provider.id}/available-models?${params}`, { placeholderData: (old) => old });
  const refresh = useTeamMutation<void, CheckReport & { changes: DiscoveryChanges }>({ path: `/providers/${provider.id}/discover`, refresh: REFRESH });
  const names = provider.models.map((m) => m.upstream_id);
  const offers = new Map(Object.entries(known));
  const problems = [...choiceProblems(offers, choices), ...Object.values(choices).filter((c) => names.includes(c.name)).map((c) => `${c.name}: this name is already configured`)];
  const add = useTeamMutation<void, { ids: string[] }>({ path: `/providers/${provider.id}/import`, refresh: REFRESH, success: "Models imported. No policy has changed.", body: () => ({ models: Object.entries(choices).map(([id, c]) => modelBody(id, offers.get(id)?.kind ?? "chat", c)) }) });
  const free = provider.is_local;
  const missingKey = provider.needs_credential && !provider.credential_hint;
  const choose = (next: Choices) => {
    setKnown({ ...known, ...Object.fromEntries((page.data?.models ?? []).filter((o) => next[o.id]).map((o) => [o.id, o])) });
    setChoices(next);
  };
  const picked = Object.keys(choices).length;
  return (
    <Card>
      <CardHeader title="Available from the provider" hint={provider.discovery.discovered_at ? `${count(provider.discovery.available)} models, refreshed ${ago(provider.discovery.discovered_at)}` : "Not refreshed yet"}
        actions={manage && <Button size="sm" variant="outline" disabled={refresh.isPending || missingKey} onClick={() => refresh.mutate(undefined, { onSuccess: (r) => (r.ok ? toast.success("Models refreshed") : toast.error(`${r.message}. ${r.remedy}`)) })}><RefreshCw className={refresh.isPending ? "animate-spin" : ""} /> Refresh models</Button>} />
      <div className="space-y-3 px-4 pb-4">
        <p className="text-xs text-muted-foreground">Refreshing is one free request to the provider{provider.discovery_interval_minutes ? `, repeated every ${count(provider.discovery_interval_minutes)} minutes` : ""}. It counts against the provider&apos;s request limits, never against your token budget.</p>
        {provider.discovery.status === "failed" && <p role="alert" className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-sm">The last refresh failed {ago(provider.discovery.attempted_at)}: {provider.discovery.error}{provider.discovery.discovered_at && ". The list below is from before."}</p>}
        {provider.discovery.discovered_at && <>
          <OfferFilters search={search} onSearch={(s) => { setSearch(s); setOffset(0); }} kind={kind} onKind={(k) => { setKind(k); setOffset(0); }} />
          <Loaded query={page}>{(d) => d.models.length === 0 ? <p className="py-4 text-center text-sm text-muted-foreground">No model matches.</p> : <>
            <OfferList offers={d.models} choices={choices} onChoices={choose} freeByDefault={free} taken={names} selectable={manage} status={(o) => { const { state, configured } = o as ListedOffer; return { node: <ModelStateBadge state={state} />, fixed: configured || state === "unavailable" }; }} />
            {d.total > PAGE && <div className="flex items-center justify-between text-xs text-muted-foreground tabular-nums"><span>{offset + 1} to {Math.min(offset + PAGE, d.total)} of {count(d.total)}</span><span className="flex gap-1.5"><Button size="xs" variant="outline" disabled={offset === 0} onClick={() => setOffset(offset - PAGE)}>Previous</Button><Button size="xs" variant="outline" disabled={offset + PAGE >= d.total} onClick={() => setOffset(offset + PAGE)}>Next</Button></span></div>}
          </>}</Loaded>
        </>}
        {manage && <ManualModel onAdd={(o) => { setKnown({ ...known, [o.id]: o }); setChoices({ ...choices, [o.id]: choiceFor(o, [...names, ...Object.values(choices).map((c) => c.name)], free) }); }} />}
        {Object.keys(choices).some((id) => offers.has(id) && !page.data?.models.some((m) => m.id === id)) && <div className="space-y-2"><h3 className="text-sm font-medium">Also selected</h3><OfferList offers={Object.keys(choices).filter((id) => offers.has(id) && !page.data?.models.some((m) => m.id === id)).map((id) => offers.get(id)!)} choices={choices} onChoices={setChoices} freeByDefault={free} /></div>}
        {problems.length > 0 && <ul role="alert" className="space-y-1 text-sm text-destructive">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
        {picked > 0 && <div className="sticky bottom-3 flex flex-wrap items-center justify-between gap-2 rounded-md border bg-popover p-3 shadow-lg"><span className="text-sm">{plural(picked, "model")} selected</span><span className="flex gap-2"><Button size="sm" variant="ghost" onClick={() => setChoices({})}>Clear</Button><Button size="sm" disabled={problems.length > 0 || add.isPending} onClick={() => add.mutate(undefined, { onSuccess: () => setChoices({}) })}>Import {plural(picked, "model")}</Button></span></div>}
      </div>
    </Card>
  );
}

export function ModelsTab({ provider }: { provider: Provider }) {
  return <div className="space-y-4"><Changes provider={provider} /><Configured provider={provider} />{!provider.simulated && <Available provider={provider} />}</div>;
}
