"use client";

import { Check, CircleDashed, ExternalLink, Search, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { Badge, Card, Definition, EmptyState, Field, Loaded, PageHeader, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { choiceFor, choiceProblems, type Choices, ManualModel, Mark, modelBody, OfferFilters, OfferList, PriceText, REFRESH } from "@/features/providers/shared";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { errorMessage } from "@/lib/api";
import { duration, money, plural } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Auth, CheckReport, Offer, Options, Preset, PresetList, Provider } from "@/types/api";

const STEPS = ["Provider", "Connection", "Check", "Models", "Review"];
const CATEGORIES = [["", "All"], ["hosted", "Hosted"], ["self_hosted", "Self-hosted"], ["custom", "Custom"]] as const;
const AUTH: Record<Auth, string> = { bearer: "Bearer token", "api-key": "api-key header", "x-api-key": "x-api-key header", "x-goog-api-key": "x-goog-api-key header", none: "No key (local endpoints only)" };

type Validation = CheckReport & { listed: boolean; models: Offer[] };
export interface ConnectionForm { name: string; slug: string; baseUrl: string; auth: Auth; key: string; options: Options; timeout: string; connect: string; concurrency: string }
const DEFAULTS = { timeout: "30000", connect: "5000", concurrency: "64" };

export const slugOf = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 34).replace(/-+$/, "");

export function freeSlug(name: string, taken: string[]): string {
  const base = slugOf(name) || "provider";
  const used = new Set([...taken, "relay", "new"]);
  let out = base;
  for (let n = 2; used.has(out); n++) out = `${base}-${n}`;
  return out;
}

function connectionBody(preset: Preset, c: ConnectionForm) {
  return { preset: preset.id, base_url: c.baseUrl || undefined, auth: c.auth, api_key: c.auth === "none" ? undefined : c.key || undefined, connect_timeout_ms: Number(c.connect), ...(preset.tunable ? { options: c.options } : {}) };
}

export function CheckSteps({ report }: { report: CheckReport }) {
  return (
    <ol className="space-y-2" aria-label="Connection check">
      {report.steps.map((s) => (
        <li key={s.name} className="flex items-start gap-2.5 text-sm">
          {s.state === "passed" ? <Check className="mt-0.5 size-4 text-success" aria-hidden /> : s.state === "failed" ? <X className="mt-0.5 size-4 text-destructive" aria-hidden /> : <CircleDashed className="mt-0.5 size-4 text-muted-foreground" aria-hidden />}
          <span className="min-w-0"><span className={s.state === "skipped" ? "text-muted-foreground" : ""}>{s.name}</span><span className="sr-only">: {s.state}</span>{s.detail && <span className="block text-xs break-words text-muted-foreground">{s.detail}</span>}</span>
        </li>
      ))}
    </ol>
  );
}

function Choose({ list, chosen, onChoose }: { list: PresetList; chosen?: string; onChoose: (p: Preset) => void }) {
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState("");
  const wanted = search.trim().toLowerCase();
  const found = list.presets.filter((p) => (!category || p.category === category) && `${p.name} ${p.id}`.toLowerCase().includes(wanted));
  return (
    <div className="space-y-4 p-4">
      <div className="flex flex-wrap items-center gap-3">
        <div className="relative min-w-52 flex-1"><Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden /><Input type="search" aria-label="Search providers" placeholder="Search providers" className="pl-8" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
        <div role="group" aria-label="Category" className="flex rounded-md border p-0.5">{CATEGORIES.map(([id, name]) => <button key={id} type="button" aria-pressed={category === id} onClick={() => setCategory(id)} className={cn("h-7 rounded px-2.5 text-xs font-medium text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", category === id && "bg-accent text-foreground")}>{name}</button>)}</div>
      </div>
      {found.length === 0 ? <EmptyState icon={Search} title="No provider matches">If the service speaks the OpenAI protocol, use the OpenAI-compatible endpoint.</EmptyState> : (
        <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{found.map((p) => (
          <li key={p.id}><button type="button" disabled={!!p.unavailable} aria-pressed={chosen === p.id} onClick={() => onChoose(p)} data-testid={`preset-${p.id}`} className="flex h-full w-full items-start gap-3 rounded-lg border p-3 text-left outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60 aria-pressed:border-primary">
            <Mark preset={p.id} />
            <span className="min-w-0"><span className="block text-sm font-medium">{p.name}</span><span className="block text-xs text-muted-foreground">{p.unavailable || (p.category === "hosted" ? "Hosted API" : p.category === "self_hosted" ? "Runs on your hardware" : "Any endpoint that speaks the protocol")}</span></span>
          </button></li>))}</ul>
      )}
      <p className="text-xs text-muted-foreground">Provider details were read from each provider&apos;s documentation on {list.read_on}.</p>
    </div>
  );
}

const SELECTS: [keyof Options, string, [string, string][]][] = [
  ["path_prefix", "Version path", [["/v1", "Add /v1"], ["", "Add nothing"]]],
  ["token_limit", "Output limit is sent as", [["max_tokens", "max_tokens"], ["max_completion_tokens", "max_completion_tokens"]]],
  ["forced_choice", "Forced tool choice is sent as", [["required", "required"], ["any", "any"]]],
  ["dimensions", "Embedding size is sent as", [["dimensions", "dimensions"], ["output_dimension", "output_dimension"]]],
];
const SWITCHES: [keyof Options, string][] = [
  ["stream_usage", "Reports usage in streams (stream_options)"], ["parallel_tool_calls", "Accepts parallel_tool_calls"], ["strict_tools", "Accepts strict tool schemas"],
  ["image_parts", "Accepts image_url parts"], ["responses", "Has a Responses API that takes store: false"],
  ["schema_with_stream", "JSON schema works with streaming"], ["schema_with_tools", "JSON schema works with tools"],
];

/** How an endpoint differs from the protocol. Only for endpoints a team runs or names itself. */
export function OptionFields({ profile, value, onChange, disabled }: { profile: Required<Options>; value: Options; onChange: (o: Options) => void; disabled?: boolean }) {
  const set = (k: keyof Options, v: string | boolean) => {
    const next: Record<string, unknown> = { ...value, [k]: v };
    if (v === profile[k]) delete next[k];
    onChange(next as Options);
  };
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2">{SELECTS.map(([k, name, items]) => <Field key={k} label={name} hint={k === "path_prefix" ? "Ignored when the base URL already ends in a version" : undefined}>{(p) => <Select {...p} className="w-full" disabled={disabled} value={String(value[k] ?? profile[k])} onChange={(e) => set(k, e.target.value)}>{items.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</Select>}</Field>)}</div>
      <div className="grid gap-2 sm:grid-cols-2">{SWITCHES.map(([k, name]) => <label key={k} className="flex items-center gap-2 text-sm"><input type="checkbox" className="size-4 accent-(--primary)" disabled={disabled} checked={Boolean(value[k] ?? profile[k])} onChange={(e) => set(k, e.target.checked)} />{name}</label>)}</div>
    </div>
  );
}

function Connection({ preset, form, setForm, taken, onNext, custom }: { preset: Preset; form: ConnectionForm; setForm: (f: ConnectionForm) => void; taken: string[]; onNext: () => void; custom: PresetList["custom_endpoints"] }) {
  const set = (change: Partial<ConnectionForm>) => setForm({ ...form, ...change });
  const used = taken.includes(form.slug);
  const editable = preset.category !== "hosted" || preset.endpoints.length > 0;
  const example = preset.endpoints[0]?.replace("*", preset.id === "bedrock" ? "eu-west-1" : "my-resource");
  return (
    <form id="connection" className="space-y-5 p-4" onSubmit={(e) => { e.preventDefault(); if (!used) onNext(); }}>
      <div className="flex items-start gap-3 rounded-md border bg-secondary/50 p-3 text-sm">
        <Mark preset={preset.id} />
        <div className="min-w-0 space-y-1"><p>{preset.setup}</p><p className="flex flex-wrap gap-x-4 gap-y-1 text-xs">{preset.key_url && <a className="inline-flex items-center gap-1 text-primary hover:underline" href={preset.key_url} target="_blank" rel="noreferrer">Get an API key <ExternalLink className="size-3" aria-hidden /></a>}{preset.docs && <a className="inline-flex items-center gap-1 text-primary hover:underline" href={preset.docs} target="_blank" rel="noreferrer">Provider documentation <ExternalLink className="size-3" aria-hidden /></a>}</p></div>
      </div>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Display name">{(p) => <Input {...p} required maxLength={80} value={form.name} onChange={(e) => set({ name: e.target.value, ...(form.slug === freeSlug(form.name, taken) ? { slug: freeSlug(e.target.value, taken) } : {}) })} />}</Field>
        <Field label="Deployment ID" error={used ? "This ID is already in use" : undefined} hint={`Clients call ${form.slug || "id"}/model. It cannot be changed later.`}>{(p) => <Input {...p} className="font-mono text-[13px]" required pattern="[a-z0-9][a-z0-9\-]{0,38}" title="Lowercase letters, digits and hyphens" value={form.slug} onChange={(e) => set({ slug: e.target.value })} />}</Field>
      </div>
      {editable ? (
        <Field label="Base URL" hint={example ? `It looks like ${preset.endpoints.join(" or ")}` : custom === "public" ? "The address before /chat/completions. Public endpoints need HTTPS; local ones must be approved by the operator." : "The address before /chat/completions. Only hosts approved by the operator of this Relay are accepted."}>{(p) => <Input {...p} type="url" className="font-mono text-[13px]" required maxLength={300} placeholder={example ?? "https://models.example.com/v1"} value={form.baseUrl} onChange={(e) => set({ baseUrl: e.target.value })} />}</Field>
      ) : <Definition className="max-w-md" items={[["Endpoint", <code key="u" className="text-xs">{preset.base_url}</code>]]} />}
      {preset.auth.length > 1 && <Field label="Sign-in">{(p) => <Select {...p} className="w-full sm:w-72" value={form.auth} onChange={(e) => set({ auth: e.target.value as Auth, key: "" })}>{preset.auth.map((a) => <option key={a} value={a}>{AUTH[a]}</option>)}</Select>}</Field>}
      {form.auth !== "none" && <Field label="API key" hint="Encrypted before it is stored, and never shown again.">{(p) => <Input {...p} type="password" autoComplete="off" required minLength={8} maxLength={500} value={form.key} onChange={(e) => set({ key: e.target.value })} />}</Field>}
      <details className="border-t pt-4"><summary className="cursor-pointer text-sm font-medium">Timeouts and concurrency</summary>
        <div className="mt-4 grid gap-4 sm:grid-cols-3">
          <Field label="Attempt timeout (ms)" hint="Local models may need longer to load.">{(p) => <Input {...p} type="number" required min={100} max={300_000} value={form.timeout} onChange={(e) => set({ timeout: e.target.value })} />}</Field>
          <Field label="Connection timeout">{(p) => <Select {...p} className="w-full" value={form.connect} onChange={(e) => set({ connect: e.target.value })}>{["1000", "2000", "5000", "10000", "30000"].map((ms) => <option key={ms} value={ms}>{Number(ms) / 1000} s</option>)}</Select>}</Field>
          <Field label="Parallel requests">{(p) => <Input {...p} type="number" required min={1} max={10_000} value={form.concurrency} onChange={(e) => set({ concurrency: e.target.value })} />}</Field>
        </div></details>
      {preset.tunable && <details className="border-t pt-4"><summary className="cursor-pointer text-sm font-medium">Compatibility</summary><p className="mt-1 mb-4 text-xs text-muted-foreground">How this endpoint differs from the protocol. The defaults suit most servers.</p><OptionFields profile={preset.profile} value={form.options} onChange={(options) => set({ options })} /></details>}
      {!!preset.limitations?.length && <div className="border-t pt-4"><h3 className="text-sm font-medium">Good to know</h3><ul className="mt-1.5 list-disc space-y-1 pl-5 text-sm text-muted-foreground">{preset.limitations.map((l) => <li key={l}>{l}</li>)}</ul></div>}
    </form>
  );
}

function Finished({ slug, name, models }: { slug: string; name: string; models: string[] }) {
  const [model, setModel] = useState(models[0] ?? "");
  const test = useTeamMutation<void, { choices: { message: { content: string | null } }[]; relay: { latency_ms: number; cost_usd: string; request_id: string } }>({
    path: "/playground/chat/completions", refresh: ["/requests", "/budgets", "/providers"], onError: () => {},
    body: () => ({ model: `${slug}/${model}`, messages: [{ role: "user", content: "Reply with the word ready." }], max_tokens: 20, relay: { cache: "bypass" } }),
  });
  const relay = test.data?.relay;
  return (
    <Card className="mx-auto max-w-2xl p-6" data-testid="setup-done">
      <h2 className="flex items-center gap-2 text-base font-medium"><Check className="size-4 text-success" aria-hidden /> {name} is set up</h2>
      <p className="mt-2 text-sm text-muted-foreground">No routing policy has changed. Clients can call its models by name, and you can add them to a policy when you are ready.</p>
      {models.length > 0 && (
        <div className="mt-5 space-y-3 rounded-md border p-4">
          <h3 className="text-sm font-medium">Send a real request</h3>
          <p className="text-sm text-muted-foreground">The connection check was free. This generates up to 20 tokens, which the provider may bill, and counts against your budgets.</p>
          <div className="flex flex-wrap gap-2"><Select aria-label="Model to test" className="min-w-48 flex-1" value={model} onChange={(e) => setModel(e.target.value)}>{models.map((m) => <option key={m}>{m}</option>)}</Select><Button size="sm" variant="outline" className="h-8" disabled={test.isPending} onClick={() => test.mutate()}>{test.isPending ? "Waiting for an answer" : "Send test request"}</Button></div>
          {!!test.error && <p role="alert" className="text-sm break-words text-destructive">{errorMessage(test.error)}</p>}
          {relay && <div className="text-sm" data-testid="test-answer"><p className="break-words">{test.data?.choices[0]?.message.content}</p><p className="mt-1 text-xs text-muted-foreground">{duration(relay.latency_ms)}, {money(Math.round(Number(relay.cost_usd) * 1e6))}. <Link className="text-primary hover:underline" href={`/app/requests?id=${relay.request_id}`}>Inspect the request</Link></p></div>}
        </div>
      )}
      <div className="mt-5 flex flex-wrap gap-2"><Button asChild size="sm"><Link href={`/app/providers/${slug}`}>Open {name}</Link></Button><Button asChild size="sm" variant="outline"><Link href="/app/routing">Add to a policy</Link></Button></div>
    </Card>
  );
}

function Wizard({ list, providers }: { list: PresetList; providers: Provider[] }) {
  const [taken] = useState(() => providers.map((p) => p.slug));
  const [step, setStep] = useState(0);
  const [preset, setPreset] = useState<Preset | null>(null);
  const [form, setForm] = useState<ConnectionForm>({ name: "", slug: "", baseUrl: "", auth: "bearer", key: "", options: {}, ...DEFAULTS });
  const [manual, setManual] = useState<Offer[]>([]);
  const [choices, setChoices] = useState<Choices>({});
  const [search, setSearch] = useState("");
  const [kind, setKind] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { if (step > 0) heading.current?.focus(); }, [step]);

  const check = useTeamMutation<void, Validation>({ path: "/providers/validate", body: () => connectionBody(preset!, form), refresh: [], onError: () => {} });
  const save = useTeamMutation<void, { id: string; slug: string }>({
    path: "/providers", refresh: REFRESH, onError: () => {},
    body: () => ({ ...connectionBody(preset!, form), name: form.name, slug: form.slug, timeout_ms: Number(form.timeout), max_concurrency: Number(form.concurrency), models: Object.entries(choices).map(([id, c]) => modelBody(id, byId.get(id)?.kind ?? "chat", c)) }),
  });

  const offers = [...manual, ...(check.data?.models ?? []).filter((o) => !manual.some((m) => m.id === o.id))];
  const byId = new Map(offers.map((o) => [o.id, o]));
  const free = preset?.category === "self_hosted";
  const visible = offers.filter((o) => (!kind || o.kind === kind) && `${o.id} ${o.name}`.toLowerCase().includes(search.trim().toLowerCase()));
  const problems = choiceProblems(byId, choices);
  const picked = Object.entries(choices);
  const unpriced = picked.filter(([, c]) => c.price.basis === "none").map(([, c]) => c.name);

  const choose = (p: Preset) => {
    if (p.id !== preset?.id) {
      setPreset(p);
      setForm({ name: p.name, slug: freeSlug(p.name, taken), baseUrl: p.base_url ?? "", auth: p.auth[0]!, key: "", options: {}, ...DEFAULTS });
      setChoices({}); setManual([]); check.reset();
    }
    setStep(1);
  };
  const runCheck = () => {
    // What was offered under other details may not be offered now.
    setChoices({}); setManual([]);
    setStep(2);
    check.mutate();
  };
  const selectShown = () => {
    const next = { ...choices };
    for (const o of visible) if (o.importable && !next[o.id]) next[o.id] = choiceFor(o, Object.values(next).map((c) => c.name), free);
    setChoices(next);
  };

  if (save.data && preset) return <Finished slug={save.data.slug} name={form.name} models={picked.filter(([id, c]) => c.price.basis !== "none" && byId.get(id)?.kind === "chat").map(([, c]) => c.name)} />;
  const report = check.data;
  return (
    <>
      <ol className="mb-4 flex gap-1.5 overflow-x-auto text-xs" aria-label="Setup steps" tabIndex={0}>{STEPS.map((name, i) => (
        <li key={name} aria-current={i === step ? "step" : undefined} className={cn("flex shrink-0 items-center gap-2 rounded-md px-2.5 py-1.5", i === step ? "bg-accent font-medium" : "text-muted-foreground")}>
          <span className={cn("flex size-4.5 items-center justify-center rounded-full border text-[10px] tabular-nums", i < step && "border-primary bg-primary text-primary-foreground")}>{i < step ? <Check className="size-3" aria-hidden /> : i + 1}</span>{name}
        </li>))}</ol>
      <Card>
        <h2 ref={heading} tabIndex={-1} className="border-b px-4 py-3 text-sm font-medium outline-none">{["Choose a provider", `Connect to ${preset?.name}`, "Check the connection", "Choose models", "Review and save"][step]}</h2>
        {step === 0 && <Choose list={list} chosen={preset?.id} onChoose={choose} />}
        {step === 1 && preset && <Connection preset={preset} form={form} setForm={setForm} taken={taken} onNext={runCheck} custom={list.custom_endpoints} />}
        {step === 2 && (
          <div className="space-y-4 p-4" aria-live="polite" aria-busy={check.isPending}>
            <p className="text-sm text-muted-foreground">Relay asks the provider for its list of models. This is free: nothing is generated.</p>
            {check.isPending && <p className="text-sm">Contacting {form.name}</p>}
            {!!check.error && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{errorMessage(check.error)}</p>}
            {report && <>
              <CheckSteps report={report} />
              {report.status === "healthy" ? <p className="text-sm">Answered in {duration(report.latency_ms)}.</p> : <div role="alert" className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-sm">{report.remedy}</div>}
            </>}
            {!check.isPending && (check.error || report?.status !== "healthy") && <Button size="sm" variant="outline" onClick={() => check.mutate()}>Check again</Button>}
          </div>
        )}
        {step === 3 && (
          <div className="space-y-3 p-4">
            {!report?.listed && <p className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-sm">The provider did not list its models. {offers.length > manual.length ? "These come from its documentation, so your key may not have access to all of them." : "Add the ones you need by hand."}</p>}
            {offers.length > 0 && <>
              <OfferFilters search={search} onSearch={setSearch} kind={kind} onKind={setKind}>
                <Button type="button" size="sm" variant="outline" className="h-8" disabled={visible.length === 0} onClick={selectShown}>Select {visible.length === offers.length ? "all" : "shown"}</Button>
                <Button type="button" size="sm" variant="ghost" className="h-8" disabled={picked.length === 0} onClick={() => setChoices({})}>Clear</Button>
              </OfferFilters>
              {visible.length > 0 ? <OfferList key={`${search}${kind}`} offers={visible} choices={choices} onChoices={setChoices} freeByDefault={free} /> : <p className="py-6 text-center text-sm text-muted-foreground">No model matches.</p>}
            </>}
            <ManualModel onAdd={(o) => { setManual([o, ...manual.filter((m) => m.id !== o.id)]); setChoices({ ...choices, [o.id]: choiceFor(o, Object.values(choices).map((c) => c.name), free) }); }} />
            {problems.length > 0 && <ul role="alert" className="space-y-1 text-sm text-destructive">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
          </div>
        )}
        {step === 4 && preset && (
          <div className="space-y-5 p-4">
            <Definition className="max-w-xl" items={[["Provider", preset.name], ["Display name", form.name], ["Deployment ID", <code key="s" className="text-xs">{form.slug}</code>], ["Endpoint", <code key="u" className="text-xs">{form.baseUrl || preset.base_url || "Set by the operator"}</code>], ["Sign-in", form.auth === "none" ? "None" : `${AUTH[form.auth]}, ending in ${form.key.trim().slice(-4)}`], ["Connection check", report?.status === "healthy" ? "Passed" : "Not passed"]]} />
            <div><h3 className="mb-2 text-sm font-medium">{plural(picked.length, "model")}</h3>{picked.length === 0 ? <p className="text-sm text-muted-foreground">None yet. You can import models later.</p> : <ul className="max-h-72 divide-y overflow-y-auto rounded-md border text-sm">{picked.map(([id, c]) => <li key={id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2"><span className="min-w-0 truncate font-mono text-xs">{form.slug}/{c.name}</span>{c.price.basis === "listed" ? <PriceText price={byId.get(id)?.price} embedding={byId.get(id)?.kind === "embedding"} /> : <Badge tone={c.price.basis === "none" ? "warn" : "neutral"}>{{ custom: "Custom price", maximum: "Maximum price", free: "Free", none: "No price" }[c.price.basis]}</Badge>}</li>)}</ul>}</div>
            {unpriced.length > 0 && <p className="rounded-md border border-warning/30 bg-warning/5 px-3 py-2 text-sm">{plural(unpriced.length, "model")} without a price. Relay will not call {unpriced.length === 1 ? "it" : "them"} until you set one.</p>}
            <p className="text-sm text-muted-foreground">Saving does not add anything to a routing policy.</p>
            {!!save.error && <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive">{errorMessage(save.error)}</p>}
          </div>
        )}
        {step > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t p-3">
            <Button size="sm" variant="ghost" disabled={save.isPending} onClick={() => setStep(step - 1)}>Back</Button>
            <div className="flex flex-wrap items-center gap-3">
              {step === 3 && <span className="text-xs text-muted-foreground">{picked.length} selected</span>}
              {step === 1 && <Button size="sm" type="submit" form="connection">Check connection</Button>}
              {step === 2 && (report?.ok ? <Button size="sm" onClick={() => setStep(3)}>Continue</Button> : report && <Button size="sm" variant="outline" onClick={() => setStep(3)}>Continue anyway</Button>)}
              {step === 3 && <Button size="sm" disabled={problems.length > 0} onClick={() => { save.reset(); setStep(4); }}>Review</Button>}
              {step === 4 && <Button size="sm" disabled={save.isPending} onClick={() => save.mutate()}>{save.isPending ? "Saving" : "Save provider"}</Button>}
            </div>
          </div>
        )}
      </Card>
    </>
  );
}

export function ProviderSetupPage() {
  const { can } = useTeam();
  const presets = useTeamQuery<PresetList>("/providers/presets", { staleTime: Infinity });
  const providers = useTeamQuery<Provider[]>("/providers");
  return (
    <>
      <PageHeader title="Add a provider" description={<>Connect a hosted API or a server of your own. <Link href="/app/providers" className="text-primary underline">Back to providers</Link></>} />
      {!can("manage_config") ? <Card><EmptyState icon={X} title="Only administrators can add providers">Ask an owner or administrator of this team.</EmptyState></Card> : <Loaded query={presets}>{(list) => <Loaded query={providers}>{(rows) => <Wizard list={list} providers={rows} />}</Loaded>}</Loaded>}
    </>
  );
}
