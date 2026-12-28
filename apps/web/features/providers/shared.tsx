"use client";

import { AlertTriangle, ChevronDown, Search } from "lucide-react";
import { useState } from "react";

import { Badge, Field, Select, type Tone } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { count, label } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CapabilitySource, Flag, ImageRule, Offer, OfferedPrice, PriceBasis } from "@/types/api";

export const REFRESH = ["/providers", "/analytics", "/routing"];

export const FLAGS: [Flag, string, string | null][] = [
  ["supports_tools", "Tool calling", "Tools"], ["supports_tool_choice", "Forced tool choice", null],
  ["supports_streaming_tools", "Streamed tool calls", null], ["supports_parallel_tools", "Parallel tool calls", null],
  ["supports_json_mode", "JSON mode", "JSON"], ["supports_json_schema", "Structured outputs", "Schemas"],
  ["supports_strict", "Strict schemas", null], ["supports_streaming", "Streaming", null],
  ["supports_temperature", "Custom temperature", null], ["supports_stop", "Stop sequences", null],
  ["supports_vision", "Image input", "Images"], ["supports_responses", "Responses API", "Responses"], ["supports_responses_tools", "Tools on the Responses API", null],
];
export const EMBEDDING_FLAGS: [Flag, string, string | null][] = [["supports_dimensions", "Custom dimensions", null]];

/** How the cost of an image is bounded, in words. */
export function imageRuleText(rule: ImageRule | null): string {
  if (!rule) return "Not known. A model with a price takes no images without it";
  const most = rule.method === "fixed" ? `${count(rule.tokens)} tokens per image` : `up to ${count(Math.ceil((rule.max * (rule.percent ?? 100)) / 100))} tokens per image, by size`;
  return `${rule.basis === "documented" ? "The provider's formula" : "An upper limit"}: ${most}${rule.max_images ? `, at most ${rule.max_images} images` : ""}`;
}

export const SOURCES: Record<CapabilitySource, [string, string]> = {
  admin: ["Set here", "An administrator of this team set it"],
  live: ["Observed", "Seen in a real request to this deployment"],
  discovery: ["Provider", "The provider's own model list says so"],
  documentation: ["Docs", "The provider's documentation says so"],
  fixture: ["Simulated", "Only seen against a simulated server"],
  unknown: ["Assumed", "Nobody says. Relay assumes plain chat only"],
};

export function SourceTag({ source }: { source: CapabilitySource | undefined }) {
  const [name, hint] = SOURCES[source ?? "unknown"];
  return <span title={hint} className={cn("text-[11px]", source === "admin" ? "text-info" : source && source !== "unknown" ? "text-muted-foreground" : "text-warning")}>{name}</span>;
}

/** Letters instead of logos: the marks belong to the providers and most may not be redistributed. */
const MARKS: Record<string, string> = {
  openai: "OA", anthropic: "An", gemini: "Ge", groq: "Gq", mistral: "Mi", deepseek: "DS", openrouter: "OR",
  together: "To", "azure-openai": "Az", bedrock: "Be", ollama: "Ol", vllm: "vL", "lm-studio": "LM", "openai-compatible": "{ }", mock: "Si",
};
export function Mark({ preset, className }: { preset: string; className?: string }) {
  return <span aria-hidden className={cn("flex size-9 shrink-0 items-center justify-center rounded-md border bg-secondary font-mono text-xs font-medium", className)}>{MARKS[preset] ?? preset.slice(0, 2)}</span>;
}

const DIAGNOSIS: Record<string, [string, Tone]> = {
  healthy: ["Healthy", "good"], degraded: ["Degraded", "warn"], unreachable: ["Unreachable", "bad"],
  invalid_credentials: ["Invalid credentials", "bad"], insufficient_permissions: ["Insufficient permissions", "bad"],
  rate_limited: ["Rate limited", "warn"], invalid_response: ["Invalid response", "bad"],
  unsupported_protocol: ["Unsupported protocol", "warn"], model_unavailable: ["Model unavailable", "warn"], unlisted: ["Key accepted", "good"],
  disabled: ["Disabled", "neutral"], unknown: ["Not checked", "neutral"], not_configured: ["Needs a key", "neutral"],
};
export function DiagnosisBadge({ status }: { status: string }) {
  const [text, tone] = DIAGNOSIS[status] ?? [label(status), "neutral"];
  return <Badge tone={tone} dot>{text}</Badge>;
}

const usd = (micro: number) => `$${(micro / 1e6).toFixed(micro % 10_000 ? 4 : 2)}`;
const BASIS: Record<PriceBasis, [string, Tone, string]> = {
  list: ["List price", "neutral", "From the provider's list or documentation"],
  custom: ["Custom", "info", "Entered by an administrator"],
  maximum: ["Maximum", "warn", "The most a call may cost. Charges are recorded as estimates"],
  free: ["Free", "good", "Nothing is charged"],
};

export function PriceText({ price, embedding, className }: { price: OfferedPrice | null | undefined; embedding?: boolean; className?: string }) {
  if (!price) return <Badge tone="warn" className={className}>No price</Badge>;
  const [name, tone, hint] = BASIS[price.basis];
  return (
    <span className={cn("inline-flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground tabular-nums", className)}>
      {price.basis !== "free" && <span>{usd(price.input_micro_per_mtok)} in{!embedding && `, ${usd(price.output_micro_per_mtok)} out`}{price.cached_input_micro_per_mtok != null && `, ${usd(price.cached_input_micro_per_mtok)} cached`} per 1M</span>}
      <span title={price.source || hint}><Badge tone={tone}>{name}</Badge></span>
    </span>
  );
}

export function CapabilityBadges({ of, kind }: { of: Record<Flag, boolean>; kind: string }) {
  if (kind === "embedding") return <Badge tone="info">Embeddings</Badge>;
  return (
    <span className="flex flex-wrap gap-1">
      {FLAGS.map(([flag, , short]) => short && of[flag] && <Badge key={flag} tone="info">{short}</Badge>)}
      {!of.supports_streaming && <Badge>No streaming</Badge>}
      {!of.supports_temperature && <Badge>No temperature</Badge>}
      {!of.supports_stop && <Badge>No stop</Badge>}
    </span>
  );
}

// --- prices as typed ---------------------------------------------------------

export interface PriceDraft { basis: "listed" | "custom" | "maximum" | "free" | "none"; input: string; output: string; cached: string }
export const NO_PRICE: PriceDraft = { basis: "none", input: "", output: "", cached: "" };

export function priceBody(p: PriceDraft, embedding: boolean): Record<string, unknown> | undefined {
  if (p.basis === "none" || p.basis === "listed") return undefined;
  if (p.basis === "free") return { input_usd_per_mtok: "0", output_usd_per_mtok: "0", basis: "free", source: "Marked as free by an administrator" };
  return { input_usd_per_mtok: p.input, output_usd_per_mtok: embedding ? "0" : p.output, basis: p.basis, ...(p.cached ? { cached_input_usd_per_mtok: p.cached } : {}) };
}

export function priceProblem(p: PriceDraft, embedding: boolean): string | undefined {
  if (p.basis !== "custom" && p.basis !== "maximum") return undefined;
  const bad = (v: string) => v.trim() === "" || !(Number(v) >= 0);
  if (bad(p.input) || (!embedding && bad(p.output))) return "Enter the price per million tokens";
  if (Number(p.input) === 0 && (embedding || Number(p.output) === 0)) return "For a price of zero choose Free";
  return undefined;
}

export function PriceFields({ value, onChange, embedding, listed, none = true }: { value: PriceDraft; onChange: (p: PriceDraft) => void; embedding: boolean; listed?: OfferedPrice | null; none?: boolean }) {
  const hints: Record<PriceDraft["basis"], string> = {
    listed: listed?.source ? `Source: ${listed.source}` : "",
    custom: "What you pay, in USD per million tokens.",
    maximum: "Use this when you only know an upper bound. Budgets reserve it and charges are marked as estimates.",
    free: "Charged at zero, on purpose. For models on your own hardware, whose cost Relay does not track.",
    none: "Relay will not call the model until a price is set, because it could not hold a budget to it.",
  };
  const input = (k: "input" | "output" | "cached", name: string, required = true) => (
    <Field label={name}>{(p) => <Input {...p} type="number" min={0} step="any" inputMode="decimal" required={required} value={value[k]} onChange={(e) => onChange({ ...value, [k]: e.target.value })} />}</Field>
  );
  return (
    <div className="space-y-3">
      <Field label="Price" hint={hints[value.basis]}>{(p) => (
        <Select {...p} className="w-full sm:w-64" value={value.basis} onChange={(e) => onChange({ ...value, basis: e.target.value as PriceDraft["basis"] })}>
          {listed && <option value="listed">Provider&apos;s list price</option>}
          <option value="custom">Custom price</option>
          <option value="maximum">Maximum price</option>
          <option value="free">Free</option>
          {none && <option value="none">Not known yet</option>}
        </Select>
      )}</Field>
      {value.basis === "listed" && <PriceText price={listed} embedding={embedding} />}
      {(value.basis === "custom" || value.basis === "maximum") && (
        <div className="grid gap-3 sm:grid-cols-3">
          {input("input", "Input (USD per 1M)")}{!embedding && input("output", "Output (USD per 1M)")}{input("cached", "Cached input, if different", false)}
        </div>
      )}
    </div>
  );
}

// --- choosing models from what a provider offers -----------------------------

export interface Choice { name: string; enabled: boolean; price: PriceDraft; flags: Partial<Record<Flag, boolean>>; context: string }
export type Choices = Record<string, Choice>;

export function choiceFor(offer: Offer, taken: Iterable<string>, freeByDefault: boolean): Choice {
  // Names in Relay allow fewer characters than some providers use.
  const clean = offer.id.replace(/[^\w.:/@~+-]/g, "-").slice(0, 120);
  const used = new Set(taken);
  let name = clean;
  for (let n = 2; used.has(name); n++) name = `${clean}-${n}`;
  const price: PriceDraft = { ...NO_PRICE, basis: offer.price ? "listed" : freeByDefault ? "free" : "none" };
  return { name, enabled: true, price, flags: {}, context: "" };
}

export function modelBody(id: string, kind: Offer["kind"], c: Choice): Record<string, unknown> {
  const price = priceBody(c.price, kind === "embedding");
  return {
    upstream_id: c.name, kind, enabled: c.enabled, ...c.flags,
    ...(c.name !== id ? { provider_model: id } : {}),
    ...(c.context ? { context_window: Number(c.context) } : {}),
    ...(price ? { price } : {}),
  };
}

const NAME = /^[\w.:/@~+-]{1,120}$/;
export function choiceProblems(offers: Map<string, Offer>, choices: Choices): string[] {
  const out: string[] = [];
  const names = Object.values(choices).map((c) => c.name);
  for (const [id, c] of Object.entries(choices)) {
    if (!NAME.test(c.name)) out.push(`${id}: the name may contain letters, digits and . : / @ ~ + - _`);
    if (names.filter((n) => n === c.name).length > 1) out.push(`${id}: another model has the same name`);
    const price = priceProblem(c.price, offers.get(id)?.kind === "embedding");
    if (price) out.push(`${id}: ${price.charAt(0).toLowerCase()}${price.slice(1)}`);
  }
  return out;
}

export function OfferFilters({ search, onSearch, kind, onKind, children }: { search: string; onSearch: (s: string) => void; kind: string; onKind: (k: string) => void; children?: React.ReactNode }) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <div className="relative min-w-48 flex-1">
        <Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden />
        <Input type="search" aria-label="Search models" placeholder="Search models" className="h-8 pl-8" value={search} onChange={(e) => onSearch(e.target.value)} />
      </div>
      <Select aria-label="Kind of model" value={kind} onChange={(e) => onKind(e.target.value)}><option value="">All kinds</option><option value="chat">Chat</option><option value="embedding">Embeddings</option></Select>
      {children}
    </div>
  );
}

function OfferRow({ offer, choice, status, onToggle, onChange }: { offer: Offer; choice?: Choice; status?: React.ReactNode; onToggle?: () => void; onChange: (c: Choice) => void }) {
  const [open, setOpen] = useState(false);
  const embedding = offer.kind === "embedding";
  const flags = embedding ? EMBEDDING_FLAGS : FLAGS;
  // Discovery warns about gaps that may have been filled in here since.
  const warnings = offer.warnings.filter((w) => !(choice && ((w.startsWith("No price") && choice.price.basis !== "none") || (w.includes("context window") && choice.context))));
  return (
    <li className={cn("px-3 py-2.5 text-sm", choice && "bg-accent/40")} data-testid={`offer-${offer.id}`}>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <label className={cn("flex min-w-0 flex-1 basis-60 items-start gap-3", onToggle && "cursor-pointer")}>
          {onToggle && <input type="checkbox" className="mt-1 size-4 shrink-0 accent-(--primary)" checked={!!choice} disabled={!offer.importable} onChange={onToggle} aria-label={`Select ${offer.id}`} />}
          <span className="min-w-0"><span className="block truncate font-medium">{offer.name}</span><span className="block truncate font-mono text-xs text-muted-foreground">{offer.id}</span></span>
        </label>
        {status}
        <span className="text-xs text-muted-foreground tabular-nums">{offer.sources.context_window?.source === "unknown" ? "Context unknown" : `${count(offer.capabilities.context_window)} context`}</span>
        <CapabilityBadges of={offer.capabilities} kind={offer.kind} />
        {(!choice || choice.price.basis === "listed") && <PriceText price={offer.price} embedding={embedding} />}
        {choice && <Button type="button" size="xs" variant="ghost" aria-expanded={open} onClick={() => setOpen(!open)}>Configure <ChevronDown className={cn("transition-transform", open && "rotate-180")} /></Button>}
      </div>
      {(offer.note || (choice && warnings.length > 0)) && (
        <ul className="mt-1.5 space-y-0.5 pl-7 text-xs text-warning">{[offer.note, ...(choice ? warnings : [])].filter(Boolean).map((w) => <li key={w} className="flex gap-1.5"><AlertTriangle className="mt-0.5 size-3 shrink-0" aria-hidden />{w}</li>)}</ul>
      )}
      {choice && open && (
        <div className="mt-3 space-y-4 border-t pt-3 sm:pl-7">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Name in Relay" hint="Clients use it after the deployment ID.">{(p) => <Input {...p} className="font-mono text-[13px]" maxLength={120} value={choice.name} onChange={(e) => onChange({ ...choice, name: e.target.value })} />}</Field>
            <Field label={embedding ? "Max input (tokens)" : "Context window (tokens)"} hint={<>Now {count(offer.capabilities.context_window)}. <SourceTag source={offer.sources.context_window?.source} /></>}>{(p) => <Input {...p} type="number" min={1} placeholder="Keep" value={choice.context} onChange={(e) => onChange({ ...choice, context: e.target.value })} />}</Field>
          </div>
          <PriceFields value={choice.price} embedding={embedding} listed={offer.price} onChange={(price) => onChange({ ...choice, price })} />
          <fieldset>
            <legend className="text-sm font-medium">Capabilities</legend>
            <p className="text-xs text-muted-foreground">Relay refuses requests that need something not ticked. Change only what you know.</p>
            <div className="mt-2 grid gap-2 sm:grid-cols-2">{flags.map(([flag, name]) => {
              const on = choice.flags[flag] ?? offer.capabilities[flag];
              return <label key={flag} className="flex items-center gap-2"><input type="checkbox" className="size-4 accent-(--primary)" checked={on} onChange={(e) => {
                const rest = { ...choice.flags };
                delete rest[flag];
                // Back to what the provider says is not an override.
                onChange({ ...choice, flags: e.target.checked === offer.capabilities[flag] ? rest : { ...rest, [flag]: e.target.checked } });
              }} />{name} <SourceTag source={flag in choice.flags ? "admin" : offer.sources[flag]?.source} /></label>;
            })}</div>
          </fieldset>
        </div>
      )}
    </li>
  );
}

const PAGE = 60;

export function OfferList({ offers, choices, onChoices, freeByDefault, taken, selectable = true, status }: {
  offers: Offer[]; choices: Choices; onChoices: (c: Choices) => void; freeByDefault: boolean; taken?: string[]; selectable?: boolean;
  /** Extra text for a row, and whether it can be chosen. */
  status?: (offer: Offer) => { node: React.ReactNode; fixed: boolean };
}) {
  const [shown, setShown] = useState(PAGE);
  const names = [...(taken ?? []), ...Object.values(choices).map((c) => c.name)];
  const toggle = (offer: Offer) => {
    const next = { ...choices };
    if (next[offer.id]) delete next[offer.id];
    else next[offer.id] = choiceFor(offer, names, freeByDefault);
    onChoices(next);
  };
  return (
    <>
      <ul className="divide-y rounded-md border" aria-label="Offered models">
        {offers.slice(0, shown).map((o) => {
          const extra = status?.(o);
          return <OfferRow key={o.id} offer={o} choice={choices[o.id]} status={extra?.node} onToggle={selectable && !extra?.fixed ? () => toggle(o) : undefined} onChange={(c) => onChoices({ ...choices, [o.id]: c })} />;
        })}
      </ul>
      {offers.length > shown && <Button type="button" size="sm" variant="outline" className="mt-2" onClick={() => setShown(shown + PAGE)}>Show {Math.min(PAGE, offers.length - shown)} more of {count(offers.length)}</Button>}
    </>
  );
}

/** An offer for a model that the provider does not list. Everything about it is unknown. */
export function manualOffer(id: string, kind: Offer["kind"]): Offer {
  const off = Object.fromEntries([...FLAGS, ...EMBEDDING_FLAGS].map(([f]) => [f, false])) as Record<Flag, boolean>;
  const chat = kind === "chat";
  return {
    id, name: id, kind, importable: true, price: null, lifecycle: "active", note: "", documented: false, sources: {},
    capabilities: { ...off, supports_streaming: chat, supports_temperature: chat, supports_stop: chat, context_window: 8192, max_output_tokens: 4096, embedding_dimensions: null, reasoning_efforts: [], image_rule: null },
    warnings: ["No price is known. Relay will not call the model until you set one", "The context window is unknown, so a small one is assumed"],
  };
}

export function ManualModel({ onAdd }: { onAdd: (offer: Offer) => void }) {
  const [id, setId] = useState("");
  const [kind, setKind] = useState<Offer["kind"]>("chat");
  const add = () => { if (id.trim()) { onAdd(manualOffer(id.trim(), kind)); setId(""); } };
  return (
    <div className="flex flex-wrap items-end gap-2">
      <Field label="Model not listed?" className="min-w-48 flex-1">{(p) => <Input {...p} className="font-mono text-[13px]" placeholder="Model ID, as the provider spells it" maxLength={200} pattern="[\w.:\/@~+\-]+" value={id} onChange={(e) => setId(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); add(); } }} />}</Field>
      <Select aria-label="What the model serves" value={kind} onChange={(e) => setKind(e.target.value as Offer["kind"])}><option value="chat">Chat</option><option value="embedding">Embeddings</option></Select>
      <Button type="button" variant="outline" size="sm" className="h-8" disabled={!id.trim()} onClick={add}>Add</Button>
    </div>
  );
}
