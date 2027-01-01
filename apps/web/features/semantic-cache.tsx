"use client";

import { Plus } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { Badge, Card, CardHeader, Confirm, Definition, Field, Loaded, Select, StatusBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { count, date, label, money, percent, plural } from "@/lib/format";
import { semanticReason } from "@/lib/semantic";
import type { Policy, Provider } from "@/types/api";

type Mode = "off" | "observe" | "serve";
interface Settings {
  alias: string; mode: Mode; embedding_model_id: string; scope: "key" | "project" | "team"; threshold: number; margin: number;
  ttl_seconds: number; max_entries: number; deadline_ms: number; same_subject: boolean; protected_terms: string[];
}
interface Statistics {
  asked: number; lookups: number; results: Record<string, number>; reasons: { result: string; reason: string; requests: number }[];
  saved_micro: number; would_have_saved_micro: number; lookup_micro: number; unknown_lookup_micro: number; net_micro: number;
  net_if_served_micro: number; match_rate: number | null; break_even_rate: number | null;
}
interface Evidence { since: string; lookups: number; matches: number; same_words: number; different_words: number; lowest_similarity: number | null; enough: boolean; needed: number }
export interface Item extends Settings { id: string; embedding_model: string; confirmed_at: string | null; entries: number; statistics: Statistics | null; evidence: Evidence }
interface Overview { available: boolean; days: number; items: Item[]; without_settings: Statistics | null }

const SCOPES = { key: "Requests of one API key", project: "Keys of the same project", team: "All keys of the team with the same rights" };
const DEFAULTS: Omit<Settings, "alias" | "embedding_model_id"> = { mode: "observe", scope: "key", threshold: 0.95, margin: 0.02, ttl_seconds: 3600, max_entries: 1000, deadline_ms: 500, same_subject: true, protected_terms: [] };

function EvidenceText({ e }: { e: Evidence }) {
  if (e.matches === 0) return <>Nothing has matched since {date(e.since)}, so there is no evidence for these settings yet.</>;
  return <>Since {date(e.since)}, {plural(e.matches, "question")} of {count(e.lookups)} would have been answered from a similar one. {count(e.same_words)} had an answer with the same words, {count(e.different_words)} with other words.{!e.enough && ` That is too few to conclude anything: even without a single wrong match, ${e.needed} are needed to put the error rate below about 3%.`} Whether the matches were right is not measured; compare them in the request logs.</>;
}

function Form({ item, aliases, models, onDone }: { item: Item | null; aliases: string[]; models: { id: string; ref: string; local: boolean }[]; onDone: () => void }) {
  const [s, setS] = useState<Settings>(item ?? { alias: aliases[0] ?? "", embedding_model_id: models[0]?.id ?? "", ...DEFAULTS });
  const [terms, setTerms] = useState((item?.protected_terms ?? []).join(", "));
  const set = (change: Partial<Settings>) => setS({ ...s, ...change });
  const save = useTeamMutation<void>({
    method: item ? "PATCH" : "POST", path: item ? `/semantic-caches/${item.id}` : "/semantic-caches", refresh: ["/semantic-caches"], success: "Semantic cache saved",
    body: () => ({
      ...(item ? {} : { alias: s.alias, mode: s.mode }), embedding_model_id: s.embedding_model_id, scope: s.scope, threshold: s.threshold, margin: s.margin, ttl_seconds: s.ttl_seconds,
      max_entries: s.max_entries, deadline_ms: s.deadline_ms, same_subject: s.same_subject, protected_terms: terms.split(",").map((t) => t.trim()).filter(Boolean),
    }),
  });
  const chosen = models.find((m) => m.id === s.embedding_model_id);
  const number = (name: "threshold" | "margin" | "ttl_seconds" | "max_entries" | "deadline_ms", title: string, hint: string, min: number, max: number, step = 1) => (
    <Field label={title} hint={hint}>{(p) => <Input {...p} type="number" required min={min} max={max} step={step} value={s[name]} onChange={(e) => set({ [name]: Number(e.target.value) })} />}</Field>
  );
  return (
    <form className="space-y-4 border-t p-4" onSubmit={(e) => { e.preventDefault(); save.mutate(undefined, { onSuccess: onDone }); }}>
      <div className="grid gap-4 sm:grid-cols-2">
        {!item && <Field label="Requests sent to" hint="Choose an alias that answers public questions">{(p) => <Select {...p} className="w-full" value={s.alias} onChange={(e) => set({ alias: e.target.value })}>{aliases.map((a) => <option key={a}>{a}</option>)}</Select>}</Field>}
        <Field label="Model that embeds questions" hint={chosen && !chosen.local ? "Every eligible question is sent to this provider as well" : "Runs locally"}>{(p) => <Select {...p} className="w-full" value={s.embedding_model_id} onChange={(e) => set({ embedding_model_id: e.target.value })}>{models.map((m) => <option key={m.id} value={m.id}>{m.ref}</option>)}</Select>}</Field>
        <Field label="Share answers between" hint="End users are always kept apart">{(p) => <Select {...p} className="w-full" value={s.scope} onChange={(e) => set({ scope: e.target.value as Settings["scope"] })}>{Object.entries(SCOPES).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</Select>}</Field>
        {number("threshold", "Least similarity", "From 0.8 to 1. What fits depends on the model", 0.8, 1, 0.005)}
        {number("margin", "Distance between two answers", "Closer than this, neither is used", 0, 0.2, 0.005)}
        {number("ttl_seconds", "Keep answers for (seconds)", "At most a day", 60, 86_400)}
        {number("max_entries", "Keep at most", "The oldest answers make room", 1, 10_000)}
        {number("deadline_ms", "Wait for the embedding (ms)", "After that the request goes on without it", 20, 5000)}
      </div>
      <label className="flex items-start gap-2 text-sm"><input type="checkbox" className="mt-0.5 size-4 accent-(--primary)" checked={s.same_subject} onChange={(e) => set({ same_subject: e.target.checked })} /><span>Only match questions that name the same things<span className="block text-xs text-muted-foreground">Without this, only the similarity tells one medicine or product from another, and most matches were wrong when measured. So it is for observing only: answers are served only with it.</span></span></label>
      <Field label="Protected terms" hint="Separated by commas. Two questions have to name the same ones, such as products, plans and places">{(p) => <Input {...p} value={terms} maxLength={4000} onChange={(e) => setTerms(e.target.value)} />}</Field>
      <div className="flex gap-2"><Button type="submit" size="sm" disabled={save.isPending || !s.alias || !s.embedding_model_id}>{item ? "Save" : "Start observing"}</Button><Button type="button" size="sm" variant="ghost" onClick={onDone}>Cancel</Button></div>
    </form>
  );
}

export function CacheItem({ item, days, manage, onEdit }: { item: Item; days: number; manage: boolean; onEdit: () => void }) {
  const [asking, setAsking] = useState<"serve" | "purge" | "delete" | null>(null);
  const close = { onSettled: () => setAsking(null) };
  const mode = useTeamMutation<Mode>({ method: "PATCH", path: `/semantic-caches/${item.id}`, body: (m) => ({ mode: m, confirm: m === "serve" }), refresh: ["/semantic-caches"], success: "Semantic cache saved" });
  const purge = useTeamMutation({ path: `/semantic-caches/${item.id}/purge`, body: () => ({}), refresh: ["/semantic-caches"], success: "Stored answers removed" });
  const remove = useTeamMutation({ method: "DELETE", path: `/semantic-caches/${item.id}`, refresh: ["/semantic-caches"], success: "Semantic cache deleted" });
  const s = item.statistics;
  const looked = s ? s.lookups : 0;
  return (
    <section aria-label={item.alias} className="space-y-4 border-t p-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <h3 className="font-mono text-sm">{item.alias}</h3><StatusBadge status={item.mode === "serve" ? "active" : item.mode === "observe" ? "info" : "disabled"} text={label(item.mode)} />
        {manage && (
          <div className="ml-auto flex flex-wrap gap-2">
            {item.mode === "off" && <Button size="sm" variant="outline" disabled={mode.isPending} onClick={() => mode.mutate("observe")}>Observe</Button>}
            {item.mode === "observe" && <Button size="sm" variant="outline" onClick={() => setAsking("serve")}>Serve answers</Button>}
            {item.mode !== "off" && <Button size="sm" variant="outline" disabled={mode.isPending} onClick={() => mode.mutate("off")}>Turn off</Button>}
            <Button size="sm" variant="ghost" onClick={onEdit}>Edit</Button>
            <Button size="sm" variant="ghost" disabled={item.entries === 0} onClick={() => setAsking("purge")}>Remove answers</Button>
            <Button size="sm" variant="ghost" onClick={() => setAsking("delete")}>Delete</Button>
          </div>
        )}
      </div>
      <p className="text-xs text-muted-foreground">{item.embedding_model}, similarity from {item.threshold}. Answers shared between: {SCOPES[item.scope]}. {plural(item.entries, "answer")} stored.</p>
      {!s ? <p className="text-sm text-muted-foreground">No request has asked for it in the last {days} days. Clients opt in with <code className="text-xs">{'"relay": {"semantic_cache": true}'}</code>.</p> : (
        <>
          <Definition items={[
            ["Requests that asked for it", count(s.asked)],
            ["Answered from a similar question", `${count(s.results.hit ?? 0)}${looked ? ` (${percent((s.results.hit ?? 0) / looked)} of ${count(looked)} lookups)` : ""}`],
            ...(s.results.would_hit ? [["Matched while observing, not used", `${count(s.results.would_hit)}, worth ${money(s.would_have_saved_micro)}`] as [string, string]] : []),
            ["Answers not generated, estimated", money(s.saved_micro)],
            ["Paid for all lookups", `${money(s.lookup_micro)}${s.unknown_lookup_micro ? `, of which ${money(s.unknown_lookup_micro)} is assumed` : ""}`],
            ["Net, estimated", <span key="n" className={s.net_micro < 0 ? "text-destructive" : undefined}>{money(s.net_micro)}</span>],
          ]} />
          {looked > 0 && <p className={s.net_if_served_micro < 0 ? "text-sm text-destructive" : "text-sm text-muted-foreground"}>{!s.match_rate ? "No lookup has matched, so looking has only cost money and time." : s.break_even_rate === null ? "The answers that matched had cost nothing to generate, so looking only adds cost." : `${percent(s.match_rate)} of lookups matched. They pay for themselves from about ${percent(s.break_even_rate)}.${s.net_if_served_micro < 0 ? " At this rate looking costs more than it saves." : ""}`}</p>}
          {s.reasons.length > 0 && <details className="text-sm"><summary className="cursor-pointer text-muted-foreground">Why others were not answered from it</summary><ul className="mt-2 space-y-1">{s.reasons.slice(0, 12).map((r) => <li key={r.result + r.reason} className="flex justify-between gap-4"><span>{semanticReason(r.reason)}</span><span className="text-muted-foreground tabular-nums">{count(r.requests)}</span></li>)}</ul></details>}
        </>
      )}
      <Confirm open={asking === "serve"} onOpenChange={(on) => !on && setAsking(null)} title="Answer from similar questions?" action="Serve answers" pending={mode.isPending} onConfirm={() => mode.mutate("serve", close)}>
        Requests to {item.alias} that opt in may get the answer to another question. This is experimental. Some of these answers can be wrong. <EvidenceText e={item.evidence} />
      </Confirm>
      <Confirm open={asking === "purge"} onOpenChange={(on) => !on && setAsking(null)} title="Remove the stored answers?" action="Remove" pending={purge.isPending} onConfirm={() => purge.mutate(undefined, close)}>The next questions are sent to a model again and are charged.</Confirm>
      <Confirm open={asking === "delete"} onOpenChange={(on) => !on && setAsking(null)} title="Delete this semantic cache?" action="Delete" pending={remove.isPending} onConfirm={() => remove.mutate(undefined, close)}>Its settings and stored answers are deleted. Charges stay in the ledger.</Confirm>
    </section>
  );
}

export function SemanticCaches() {
  const { can } = useTeam();
  const manage = can("manage_config");
  const found = useTeamQuery<Overview>("/semantic-caches");
  const policies = useTeamQuery<Policy[]>("/routing/policies");
  const providers = useTeamQuery<Provider[]>("/providers");
  const [editing, setEditing] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  const stop = useTeamMutation({ path: "/semantic-caches/stop", refresh: ["/semantic-caches"], success: "All semantic caches are off" });
  const models = (providers.data ?? []).flatMap((p) => p.models.filter((m) => m.kind === "embedding" && m.enabled && p.enabled).map((m) => ({ id: m.id, ref: `${p.slug}/${m.upstream_id}`, local: p.is_local })));
  return (
    <Card>
      <CardHeader title={<span className="inline-flex items-center gap-2">Semantic cache <Badge tone="warn">Experimental</Badge></span>} hint="Answers a public question with the stored answer to a similar one. Off until you allow it for an alias, and only for requests that opt in: single questions in plain English at temperature 0." />
      <Loaded query={found}>{(o) => {
        const free = (policies.data ?? []).map((p) => p.alias).filter((a) => !o.items.some((i) => i.alias === a));
        const form = (item: Item | null) => <Form item={item} aliases={free} models={models} onDone={() => setEditing(null)} />;
        if (!o.available) return <p className="border-t p-4 text-sm text-muted-foreground">This server runs the Python engine, which has no semantic cache.</p>;
        return (
          <>
            <p className="border-t p-4 text-sm text-muted-foreground">Observe before you serve. How much it finds depends on your questions, and its cautious rules may find nothing: in a test with one embedding model they matched none of 161 paraphrases. They made no mistake among 250 lookalikes either, but that is no proof of safety, and no person reviewed the labels. Lookups can cost more than they save.</p>
            {o.items.map((i) => (editing === i.id ? <div key={i.id}>{form(i)}</div> : <CacheItem key={i.id} item={i} days={o.days} manage={manage} onEdit={() => setEditing(i.id)} />))}
            {editing === "new" && form(null)}
            {manage && editing === null && (
              <div className="flex flex-wrap items-center gap-2 border-t p-4">
                {models.length === 0 ? <p className="text-sm text-muted-foreground">It needs an embedding model. <Link href="/app/providers" className="text-primary hover:underline">Add one</Link></p> : <Button size="sm" variant="outline" disabled={free.length === 0} onClick={() => setEditing("new")}><Plus /> Allow for an alias</Button>}
                {o.items.some((i) => i.mode !== "off") && <Button size="sm" variant="ghost" onClick={() => setStopping(true)}>Stop all</Button>}
              </div>
            )}
          </>
        );
      }}</Loaded>
      <Confirm open={stopping} onOpenChange={setStopping} title="Stop all semantic caches?" action="Stop all" pending={stop.isPending} onConfirm={() => stop.mutate(undefined, { onSettled: () => setStopping(false) })}>They are off from the next request on, and everything they stored is removed.</Confirm>
    </Card>
  );
}
