"use client";

import { closestCenter, DndContext, type DragEndEvent, KeyboardSensor, PointerSensor, useSensor, useSensors } from "@dnd-kit/core";
import { arrayMove, SortableContext, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useMutation } from "@tanstack/react-query";
import { GripVertical, ListFilter, Plus, Trash2, X } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { providerColor } from "@/components/charts";
import { Badge, Card, CardHeader, Confirm, ErrorState, Field, Loaded, PageHeader, Rows, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SimulationForm, Simulations } from "@/features/simulations";
import { DecisionTable } from "@/features/trace";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { api, errorMessage } from "@/lib/api";
import { count, duration, label, money } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Conditions, Decision, Policy, Provider, Strategy } from "@/types/api";

export type Draft = Omit<Policy, "id" | "updated_at">;
const STRATEGIES: Record<Strategy, string> = {
  priority: "Always start at the top of the list and fall back downwards.",
  lowest_cost: "Start with the model that costs least for this request.",
  lowest_latency: "Start with the model that has answered fastest recently.",
  balanced: "Score cost, latency, errors and availability with the weights below.",
  weighted_round_robin: "Spread requests over the models by the weight of each.",
};
const BLANK: Draft = { alias: "relay/", description: "", strategy: "priority", weights: { cost: 0.3, latency: 0.3, errors: 0.2, availability: 0.2 }, max_retries: 1, max_fallbacks: 2, deadline_ms: 60_000, attempt_timeout_ms: 30_000, fallback_on_timeout: true, local_only: false, enabled: true, rules: [] };

/** The same rules the API enforces, checked while typing. */
export function validatePolicy(d: Draft): string[] {
  const out: string[] = [];
  if (!/^relay\/[a-z0-9][a-z0-9-]{0,60}$/.test(d.alias)) out.push("The alias must look like relay/my-policy: lowercase letters, digits and hyphens.");
  if (d.rules.length === 0) out.push("Add at least one model.");
  if (d.attempt_timeout_ms > d.deadline_ms) out.push("One attempt cannot take longer than the whole request.");
  if (d.strategy === "balanced" && Object.values(d.weights).reduce((a, b) => a + b, 0) <= 0) out.push("At least one weight must be above zero.");
  if (d.strategy === "weighted_round_robin" && d.rules.length > 0 && d.rules.every((r) => r.weight === 0)) out.push("At least one model needs a weight above zero.");
  if (d.rules.some(({ conditions: c }) => c.min_input_tokens != null && c.max_input_tokens != null && c.min_input_tokens > c.max_input_tokens)) out.push("A condition asks for more input tokens than it allows.");
  if (d.rules.some(({ conditions: c }) => c.projects?.some((p) => !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,59}$/.test(p)))) out.push("A project takes letters, digits and . _ : -");
  return out;
}

const toDraft = ({ alias, description, strategy, weights, max_retries, max_fallbacks, deadline_ms, attempt_timeout_ms, fallback_on_timeout, local_only, enabled, rules }: Policy): Draft => ({ alias, description, strategy, weights, max_retries, max_fallbacks, deadline_ms, attempt_timeout_ms, fallback_on_timeout, local_only, enabled, rules });

interface Target { ref: string; slug: string; name: string; off: boolean }

/** Models that are often wanted together. Choosing one adds them; the policy keeps a plain list. */
export function groupsOf(providers: Provider[]): { name: string; ids: string[] }[] {
  const all = providers.filter((p) => p.enabled).flatMap((p) => p.models.filter((m) => m.enabled && m.kind === "chat").map((m) => ({ p, m })));
  const priced = all.filter(({ m }) => m.price).sort((a, b) => a.m.price!.input_micro_per_mtok + a.m.price!.output_micro_per_mtok - b.m.price!.input_micro_per_mtok - b.m.price!.output_micro_per_mtok);
  const ids = (rows: typeof all) => rows.map(({ m }) => m.id);
  return [
    { name: "Local models", ids: ids(all.filter(({ p }) => p.is_local)) },
    { name: "Hosted models", ids: ids(all.filter(({ p }) => !p.is_local)) },
    { name: "Models that can call tools", ids: ids(all.filter(({ m }) => m.supports_tools)) },
    { name: "The five cheapest models", ids: ids(priced.slice(0, 5)) },
    ...providers.filter((p) => p.enabled).map((p) => ({ name: `All of ${p.slug}`, ids: ids(all.filter((x) => x.p === p)) })),
  ].filter((g) => g.ids.length > 0);
}

const TRAITS = [["stream", "Streamed"], ["tools", "With tools"], ["images", "With images"], ["json", "Asks for JSON"]] as const;

/** Conditions in words, or nothing if there are none. */
export function conditionText(c: Conditions): string {
  const tokens = c.min_input_tokens != null && c.max_input_tokens != null ? `${count(c.min_input_tokens)} to ${count(c.max_input_tokens)} input tokens`
    : c.min_input_tokens != null ? `from ${count(c.min_input_tokens)} input tokens` : c.max_input_tokens != null ? `up to ${count(c.max_input_tokens)} input tokens` : "";
  const facts = TRAITS.flatMap(([k, name]) => (c[k] == null ? [] : [c[k] ? name.toLowerCase() : `not ${name.toLowerCase()}`]));
  return [tokens, ...facts, c.projects?.length ? `project ${c.projects.join(" or ")}` : ""].filter(Boolean).join(", ");
}

function ConditionFields({ name, value: c, disabled, onChange }: { name: string; value: Conditions; disabled: boolean; onChange: (c: Conditions) => void }) {
  const [projects, setProjects] = useState(c.projects?.join(", ") ?? "");
  // An empty field is no condition, so it is left out and not sent as null.
  const set = <K extends keyof Conditions>(key: K, value: Conditions[K]) => { const next = { ...c }; if (value === undefined) delete next[key]; else next[key] = value; onChange(next); };
  const number = (key: "min_input_tokens" | "max_input_tokens", text: string) => <Field label={text}>{(p) => <Input {...p} type="number" min={0} max={10_000_000} className="h-8" disabled={disabled} value={c[key] ?? ""} onChange={(e) => set(key, e.target.value === "" ? undefined : Number(e.target.value))} />}</Field>;
  return (
    <fieldset className="mt-2 grid gap-3 border-t pt-3 sm:grid-cols-2 lg:grid-cols-4"><legend className="sr-only">Conditions for {name}</legend>
      {number("min_input_tokens", "Input tokens from")}{number("max_input_tokens", "Input tokens up to")}
      {TRAITS.map(([k, text]) => <Field key={k} label={text}>{(p) => <Select {...p} className="h-8 w-full" disabled={disabled} value={c[k] == null ? "" : String(c[k])} onChange={(e) => set(k, e.target.value === "" ? undefined : e.target.value === "true")}><option value="">Either</option><option value="true">Only these</option><option value="false">Not these</option></Select>}</Field>)}
      <div className="sm:col-span-2"><Field label="Projects" hint="Separated by commas, as sent in X-Relay-Project.">{(p) => <Input {...p} className="h-8" disabled={disabled} value={projects} onChange={(e) => { setProjects(e.target.value); const names = e.target.value.split(",").map((s) => s.trim()).filter(Boolean); set("projects", names.length ? names : undefined); }} />}</Field></div>
    </fieldset>
  );
}

function RuleItem({ id, index, target, weight, showWeight, conditions, disabled, onWeight, onConditions, onRemove }: { id: string; index: number; target?: Target; weight: number; showWeight: boolean; conditions: Conditions; disabled: boolean; onWeight: (w: number) => void; onConditions: (c: Conditions) => void; onRemove: () => void }) {
  const [open, setOpen] = useState(false);
  const when = conditionText(conditions);
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id, disabled });
  const name = target?.ref ?? "Removed model";
  return (
    <li ref={setNodeRef} style={{ transform: CSS.Translate.toString(transform), transition }} className={cn("rounded-md border bg-card px-2 py-2", isDragging && "z-10 shadow-lg")}>
      <div className="flex items-center gap-2.5">
      <button type="button" className="touch-none rounded p-1 text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-40" disabled={disabled} {...attributes} {...listeners} aria-label={`Move ${name}`}><GripVertical className="size-4" /></button>
      <span className="w-4 text-sm text-muted-foreground tabular-nums">{index + 1}</span>
      <span className="size-2 rounded-[2px]" style={{ background: providerColor(target?.slug) }} aria-hidden />
      <span className="min-w-0 flex-1"><span className="block truncate font-mono text-[13px]">{name}</span>{when && <span className="block text-xs text-muted-foreground">When: {when}</span>}</span>
      {target?.off && <Badge tone="warn">Disabled</Badge>}
      {showWeight && <Input type="number" aria-label={`Weight of ${name}`} min={0} max={1000} className="h-7 w-20" disabled={disabled} value={weight} onChange={(e) => onWeight(Number(e.target.value))} />}
      <Button type="button" size="icon-xs" variant="ghost" aria-label={`Conditions for ${name}`} title="Conditions" aria-expanded={open} onClick={() => setOpen(!open)}><ListFilter /></Button>
      <Button type="button" size="icon-xs" variant="ghost" aria-label={`Take ${name} out`} disabled={disabled} onClick={onRemove}><X /></Button>
      </div>
      {open && <ConditionFields name={name} value={conditions} disabled={disabled} onChange={onConditions} />}
    </li>
  );
}

function Preview({ draft, valid }: { draft: Draft; valid: boolean }) {
  const { team } = useTeam();
  const [tokens, setTokens] = useState(500);
  const [stream, setStream] = useState(false);
  const [temperature, setTemperature] = useState(false);
  const [tools, setTools] = useState(false);
  const [json, setJson] = useState(false);
  const [responses, setResponses] = useState(false);
  const [effort, setEffort] = useState("");
  const [images, setImages] = useState(0);
  const [project, setProject] = useState("");
  const preview = useMutation({ mutationFn: (body: unknown) => api<Decision>(`/teams/${team.id}/routing/preview`, { method: "POST", body }) });
  const { mutate } = preview;
  const body = JSON.stringify({ policy: draft, input_tokens: tokens, max_tokens: 500, stream, custom_temperature: temperature, tools, json_format: json ? "json_schema" : null, ...(responses ? { responses, reasoning_effort: effort || null } : {}), ...(images ? { images: Array(images).fill({ width: 1024, height: 1024 }) } : {}), ...(project ? { project } : {}) });
  useEffect(() => {
    if (!valid) return;
    const timer = setTimeout(() => mutate(JSON.parse(body)), 350);
    return () => clearTimeout(timer);
  }, [body, valid, mutate]);
  return (
    <Card className="min-w-0 self-start">
      <CardHeader title="Decision preview" hint="What the unsaved policy would do now, with live prices, latency and circuits. No provider is called." />
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b px-4 pb-3 text-sm">
        <label className="flex items-center gap-2">Input tokens<Input type="number" min={1} className="h-7 w-24" value={tokens} onChange={(e) => setTokens(Math.max(1, Number(e.target.value) || 1))} /></label>
        <label className="flex items-center gap-2"><input type="checkbox" className="size-4 accent-(--primary)" checked={stream} onChange={(e) => setStream(e.target.checked)} />Streamed</label>
        <label className="flex items-center gap-2"><input type="checkbox" className="size-4 accent-(--primary)" checked={temperature} onChange={(e) => setTemperature(e.target.checked)} />Sets a temperature</label>
        <label className="flex items-center gap-2"><input type="checkbox" className="size-4 accent-(--primary)" checked={tools} onChange={(e) => setTools(e.target.checked)} />Uses tools</label>
        <label className="flex items-center gap-2"><input type="checkbox" className="size-4 accent-(--primary)" checked={json} onChange={(e) => setJson(e.target.checked)} />Asks for a JSON schema</label>
        <label className="flex items-center gap-2"><input type="checkbox" className="size-4 accent-(--primary)" checked={responses} onChange={(e) => setResponses(e.target.checked)} />Responses endpoint</label>
        {responses && <label className="flex items-center gap-2">Effort<Select className="h-7" value={effort} onChange={(e) => setEffort(e.target.value)}><option value="">Not set</option>{["none", "low", "medium", "high", "xhigh", "max"].map((e) => <option key={e}>{e}</option>)}</Select></label>}
        <label className="flex items-center gap-2" title="Counted as 1024 by 1024 pixels each">Images<Input type="number" min={0} max={10} className="h-7 w-16" value={images} onChange={(e) => setImages(Math.min(10, Math.max(0, Number(e.target.value) || 0)))} /></label>
        {draft.rules.some((r) => r.conditions.projects) && <label className="flex items-center gap-2">Project<Input className="h-7 w-28" maxLength={60} value={project} onChange={(e) => setProject(e.target.value)} /></label>}
      </div>
      <div className="p-4" data-testid="preview">
        {!valid ? <p className="text-sm text-muted-foreground">Fix the policy to see its decision.</p> : preview.error ? <ErrorState error={preview.error} /> : preview.data ? <>{preview.data.warnings?.map((w) => <p key={w} className="mb-3 rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-sm">{w}</p>)}<DecisionTable decision={preview.data} /></> : <Rows n={3} />}
      </div>
    </Card>
  );
}

function Editor({ policy, providers, draft, onSaved, onCancel, onSimulate }: { policy: Policy | null; providers: Provider[]; draft?: Draft; onSaved: (alias: string) => void; onCancel?: () => void; onSimulate: (d: Draft) => void }) {
  const { can } = useTeam();
  const disabled = !can("manage_config");
  const original = policy ? toDraft(policy) : BLANK;
  const [d, setD] = useState(draft ?? original);
  const [deleting, setDeleting] = useState(false);
  const set = (change: Partial<Draft>) => setD({ ...d, ...change });
  const problems = validatePolicy(d);
  const changed = JSON.stringify(d) !== JSON.stringify(original);
  const targets = new Map<string, Target>(providers.flatMap((p) => p.models.map((m) => [m.id, { ref: `${p.slug}/${m.upstream_id}`, slug: p.slug, name: m.display_name, off: !p.enabled || !m.enabled }])));
  const free = [...targets].filter(([id]) => !d.rules.some((r) => r.model_id === id));
  const groups = groupsOf(providers).map((g) => ({ ...g, ids: g.ids.filter((id) => !d.rules.some((r) => r.model_id === id)) })).filter((g) => g.ids.length > 0);
  const save = useTeamMutation({ method: policy ? "PUT" : "POST", path: `/routing/policies${policy ? `/${policy.id}` : ""}`, body: () => d, success: `${d.alias} saved`, refresh: ["/routing"] });
  const remove = useTeamMutation({ method: "DELETE", path: `/routing/policies/${policy?.id}`, success: "Policy deleted", refresh: ["/routing"] });
  const test = useTeamMutation<void, { relay: { provider: string; model: string; latency_ms: number; cost_usd: string; request_id: string } }>({ path: "/playground/chat/completions", body: () => ({ model: d.alias, messages: [{ role: "user", content: "Reply with the word ready." }], max_tokens: 20, relay: { cache: "bypass" } }), refresh: ["/requests", "/budgets"] });
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 4 } }), useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }));
  const onDragEnd = ({ active, over }: DragEndEvent) => {
    if (!over || active.id === over.id) return;
    const at = (id: unknown) => d.rules.findIndex((r) => r.model_id === id);
    set({ rules: arrayMove(d.rules, at(active.id), at(over.id)) });
  };
  const number = (key: "max_retries" | "max_fallbacks" | "deadline_ms" | "attempt_timeout_ms", name: string, min: number, max: number, hint?: string) => <Field label={name} hint={hint}>{(p) => <Input {...p} type="number" min={min} max={max} required disabled={disabled} value={d[key]} onChange={(e) => set({ [key]: Number(e.target.value) })} />}</Field>;
  return (
    <div className="grid gap-4 xl:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]">
      <form className="min-w-0" onSubmit={(e) => { e.preventDefault(); if (!problems.length) save.mutate(undefined, { onSuccess: () => onSaved(d.alias) }); }}>
        <Card>
          <div className="space-y-5 p-4">
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Alias" hint="Clients send this as the model.">{(p) => <Input {...p} className="font-mono text-[13px]" required disabled={disabled || policy?.alias === "relay/auto"} value={d.alias} onChange={(e) => set({ alias: e.target.value })} />}</Field>
              <Field label="Description">{(p) => <Input {...p} maxLength={200} disabled={disabled} value={d.description} onChange={(e) => set({ description: e.target.value })} />}</Field>
            </div>
            <Field label="Strategy" hint={STRATEGIES[d.strategy]}>{(p) => <Select {...p} className="w-full sm:w-64" disabled={disabled} value={d.strategy} onChange={(e) => set({ strategy: e.target.value as Strategy })}>{Object.keys(STRATEGIES).map((s) => <option key={s} value={s}>{label(s)}</option>)}</Select>}</Field>
            {d.strategy === "balanced" && (
              <fieldset className="space-y-3 rounded-md border p-3"><legend className="px-1 text-sm font-medium">Weights</legend>
                {(["cost", "latency", "errors", "availability"] as const).map((k) => <div key={k} className="flex items-center gap-4 text-sm"><span className="w-24">{label(k)}</span><Slider aria-label={`${label(k)} weight`} min={0} max={1} step={0.05} disabled={disabled} value={[d.weights[k] ?? 0]} onValueChange={([v]) => set({ weights: { ...d.weights, [k]: v ?? 0 } })} /><span className="w-9 text-right tabular-nums">{(d.weights[k] ?? 0).toFixed(2)}</span></div>)}
              </fieldset>
            )}
            <div>
              <p className="text-sm font-medium">Models</p>
              <p className="mb-2 text-xs text-muted-foreground">{d.strategy === "priority" ? "Tried from top to bottom." : "The strategy picks the order; the list breaks ties."} Drag to reorder, or focus a handle and use space and the arrow keys.</p>
              <DndContext id="rules" sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}>
                <SortableContext items={d.rules.map((r) => r.model_id)} strategy={verticalListSortingStrategy}>
                  <ol className="space-y-1.5" aria-label="Fallback order">{d.rules.map((r, i) => <RuleItem key={r.model_id} id={r.model_id} index={i} target={targets.get(r.model_id)} weight={r.weight} showWeight={d.strategy === "weighted_round_robin"} disabled={disabled} conditions={r.conditions} onConditions={(conditions) => set({ rules: d.rules.map((x) => (x === r ? { ...x, conditions } : x)) })} onWeight={(weight) => set({ rules: d.rules.map((x) => (x === r ? { ...x, weight } : x)) })} onRemove={() => set({ rules: d.rules.filter((x) => x !== r) })} />)}</ol>
                </SortableContext>
              </DndContext>
              {!disabled && free.length > 0 && <div className="mt-2 flex flex-wrap gap-2"><Select aria-label="Add a model" className="w-full sm:w-72" value="" onChange={(e) => set({ rules: [...d.rules, { model_id: e.target.value, weight: 1, conditions: {} }] })}><option value="" disabled>Add a model</option>{free.map(([id, t]) => <option key={id} value={id}>{t.ref}{t.off ? " (disabled)" : ""}</option>)}</Select>
                <Select aria-label="Add a group" className="w-full sm:w-56" value="" onChange={(e) => set({ rules: [...d.rules, ...(groups[Number(e.target.value)]?.ids ?? []).map((model_id) => ({ model_id, weight: 1, conditions: {} }))] })}><option value="" disabled>Add a group</option>{groups.map((g, i) => <option key={g.name} value={i}>{g.name} ({g.ids.length})</option>)}</Select></div>}
            </div>
            <div className="grid gap-4 sm:grid-cols-2">
              {number("max_retries", "Retries per provider", 0, 5, "Only for errors where a repeat is safe")}{number("max_fallbacks", "Fallback providers", 0, 10, "How many more may be tried")}
              {number("attempt_timeout_ms", "Attempt timeout (ms)", 100, 300_000)}{number("deadline_ms", "Request deadline (ms)", 100, 300_000, "For everything together")}
            </div>
            <div className="space-y-3">
              {([["fallback_on_timeout", "Fall back after a timeout", "The first provider may still finish and charge for its answer."], ["local_only", "Local models only", "Never send these requests to a cloud provider."], ["enabled", "Policy enabled", ""]] as const).map(([k, name, hint]) => <div key={k} className="flex items-center justify-between gap-4"><div><Label htmlFor={k}>{name}</Label>{hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}</div><Switch id={k} checked={d[k]} disabled={disabled} onCheckedChange={(v) => set({ [k]: v })} /></div>)}
            </div>
            {!disabled && problems.length > 0 && <ul role="alert" className="space-y-1 text-sm text-destructive">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
          </div>
          {!disabled && (
            <div className="flex flex-wrap items-center gap-2 border-t p-3">
              <Button type="submit" size="sm" disabled={!changed || problems.length > 0 || save.isPending}>Save policy</Button>
              <Button type="button" size="sm" variant="ghost" disabled={!changed && !onCancel} onClick={() => (onCancel ? onCancel() : setD(original))}>{onCancel ? "Cancel" : "Reset"}</Button>
              <Button type="button" size="sm" variant="outline" disabled={problems.length > 0} title="Replays past requests. No model is called" onClick={() => onSimulate(d)}>Simulate</Button>
              {policy && <Button type="button" size="sm" variant="outline" disabled={changed || test.isPending || !d.enabled} title={changed ? "Save first" : "Sends one small request, which is charged"} onClick={() => test.mutate(undefined, { onSuccess: ({ relay: r }) => toast.success(`${r.provider}/${r.model} answered in ${duration(r.latency_ms)} for ${money(Math.round(Number(r.cost_usd) * 1e6))}`), onError: (e) => toast.error(errorMessage(e)) })}>Send test request</Button>}
              {policy && policy.alias !== "relay/auto" && <Button type="button" size="sm" variant="ghost" className="ml-auto" onClick={() => setDeleting(true)}><Trash2 /> Delete</Button>}
            </div>
          )}
        </Card>
      </form>
      <Preview draft={d} valid={problems.length === 0} />
      <Confirm open={deleting} onOpenChange={setDeleting} title={`Delete ${policy?.alias}?`} action="Delete policy" pending={remove.isPending} onConfirm={() => remove.mutate(undefined, { onSuccess: () => onSaved("relay/auto"), onSettled: () => setDeleting(false) })}>Requests that name this alias fail with &quot;model not found&quot; from now on.</Confirm>
    </div>
  );
}

export function RoutingPage() {
  const { can } = useTeam();
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const policies = useTeamQuery<Policy[]>("/routing/policies");
  const providers = useTeamQuery<Provider[]>("/providers");
  const [alias, setAlias] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  // From the editor to a simulation, and from a simulation back to the editor. Neither is saved.
  const [trial, setTrial] = useState<Draft | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const current = policies.data?.find((p) => p.alias === alias) ?? policies.data?.[0];
  const go = (query: Record<string, string>) => router.replace(`${pathname}?${new URLSearchParams(query)}`, { scroll: false });
  const view = params.get("view") === "simulations" || params.has("simulate") ? "simulations" : "policies";
  const leave = () => { setTrial(null); go({ view: "simulations" }); };
  // A link such as the one of a recommendation: a saved policy with another strategy.
  const linked = policies.data?.find((p) => p.alias === params.get("simulate"));
  const strategy = params.get("strategy");
  const start = trial ?? (linked && { ...toDraft(linked), ...(strategy && strategy in STRATEGIES ? { strategy: strategy as Strategy } : {}) });
  const simulate = (d: Draft) => { setTrial(d); go({ view: "simulations" }); };
  const open = (d: Draft) => { setDraft(d); setAlias(d.alias); setCreating(!policies.data?.some((p) => p.alias === d.alias)); go({}); };
  const choose = (a: string | null) => { setDraft(null); setCreating(a === null); if (a) setAlias(a); };
  return (
    <>
      <PageHeader title="Routing" description={<>A policy is a model name of your own that Relay resolves for each request. To see why a past request went where it did, open it in the <Link className="text-primary underline underline-offset-4" href="/app/requests">request logs</Link>.</>} actions={can("manage_config") && <Button size="sm" onClick={() => { choose(null); go({}); }} disabled={creating}><Plus /> New policy</Button>} />
      <Loaded query={policies}>{(rows) => (
        <Loaded query={providers}>{(available) => (
          <Tabs value={view} onValueChange={(v) => { setTrial(null); go(v === "simulations" ? { view: v } : {}); }}>
            <TabsList><TabsTrigger value="policies">Policies</TabsTrigger><TabsTrigger value="simulations">Simulations</TabsTrigger></TabsList>
            <TabsContent value="policies" className="space-y-4 pt-2">
            <div role="group" aria-label="Policies" className="flex flex-wrap gap-2">
              {rows.map((p) => <button key={p.id} type="button" aria-pressed={!creating && p.id === current?.id} onClick={() => choose(p.alias)} className="rounded-md border bg-card px-3 py-2 text-left outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring aria-pressed:border-primary"><span className="block font-mono text-[13px]">{p.alias}</span><span className="text-xs text-muted-foreground">{p.enabled ? label(p.strategy) : "Disabled"}</span></button>)}
            </div>
              {draft && <p role="status" className="rounded-md border px-4 py-3 text-sm">This is the policy of a simulation, not yet saved. Requests are routed as before until you save it.</p>}
              {creating ? <Editor key="new" policy={null} draft={draft ?? undefined} providers={available} onSimulate={simulate} onCancel={() => choose(rows[0]?.alias ?? null)} onSaved={choose} /> : current && <Editor key={`${current.id}${current.updated_at}${draft ? "draft" : ""}`} policy={current} draft={draft ?? undefined} providers={available} onSimulate={simulate} onSaved={choose} />}
            </TabsContent>
            <TabsContent value="simulations" className="pt-2">
              {start ? <SimulationForm key={JSON.stringify(start)} start={start} policies={rows} providers={available} onCancel={leave} onStarted={(id) => { setTrial(null); go({ view: "simulations", id }); }} />
                : <Simulations id={params.get("id")} onOpen={(id) => go({ view: "simulations", ...(id ? { id } : {}) })} onNew={() => current && setTrial(toDraft(current))} onDraft={open} />}
            </TabsContent>
          </Tabs>
        )}</Loaded>
      )}</Loaded>
    </>
  );
}
