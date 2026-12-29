"use client";

import { Pencil, Plus, ShieldCheck, Trash2 } from "lucide-react";
import { useState } from "react";

import { Badge, Card, CardHeader, Confirm, EmptyState, Field, Loaded, PageHeader, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { count, label } from "@/lib/format";
import type { Guardrail, GuardrailTrial } from "@/types/api";

export const PATTERNS: Record<string, string> = {
  email: "Email addresses", phone: "Phone numbers", card: "Payment cards", iban: "Bank accounts (IBAN)",
  us_ssn: "US social security numbers", ip_address: "IPv4 addresses", secret: "API keys and private keys",
};
const KINDS: Record<Guardrail["kind"], string> = { patterns: "Sensitive data", words: "Words and phrases", tools: "Allowed tools", content: "Length, links and images" };
const MODES: Record<Guardrail["mode"], string> = { off: "Off", preview: "Preview: only record", enforce: "Enforce" };
const STAGES: Record<Guardrail["stage"], string> = { both: "Requests and answers", input: "Requests", output: "Answers" };

export interface Draft {
  name: string; kind: Guardrail["kind"]; stage: Guardrail["stage"]; action: Guardrail["action"]; mode: Guardrail["mode"];
  patterns: string[]; lines: string; maxCharacters: string; links: boolean; images: boolean;
}

export const lines = (text: string) => [...new Set(text.split("\n").map((l) => l.trim()).filter(Boolean))];

export function draftOf(rule: Guardrail | null): Draft {
  const s = rule?.settings ?? {};
  return {
    name: rule?.name ?? "", kind: rule?.kind ?? "patterns", stage: rule?.stage ?? "both", action: rule?.action ?? "redact", mode: rule?.mode ?? "preview",
    patterns: s.patterns ?? ["email", "card", "secret"], lines: (s.words ?? s.allowed ?? []).join("\n"),
    maxCharacters: s.max_characters ? String(s.max_characters) : "", links: s.links !== false, images: s.images !== false,
  };
}

export function bodyOf(d: Draft) {
  const settings: Guardrail["settings"] =
    d.kind === "patterns" ? { patterns: d.patterns }
    : d.kind === "words" ? { words: lines(d.lines) }
    : d.kind === "tools" ? { allowed: lines(d.lines) }
    : { ...(d.maxCharacters && { max_characters: Number(d.maxCharacters) }), ...(!d.links && { links: false }), ...(!d.images && { images: false }) };
  // Only text can have something taken out of it.
  const action = d.action === "redact" && d.kind !== "patterns" && d.kind !== "words" ? "block" : d.action;
  return { name: d.name, kind: d.kind, stage: d.stage, action, mode: d.mode, settings };
}

/** What is missing before the rule can be saved. */
export function draftProblem(d: Draft): string | null {
  if (d.kind === "patterns" && d.patterns.length === 0) return "Choose at least one kind of data.";
  if (d.kind === "words" && lines(d.lines).length === 0) return "Enter at least one word or phrase.";
  if (d.kind === "content" && !d.maxCharacters && d.links && d.images) return "Set a length, or refuse links or images.";
  return null;
}

/** Why an enforced rule changes how answers arrive. */
export function holdsAnswers(d: Pick<Draft, "stage" | "action" | "mode">) {
  return d.mode === "enforce" && d.stage !== "input" && d.action !== "flag";
}

function describe(rule: Guardrail) {
  const s = rule.settings;
  if (rule.kind === "patterns") return s.patterns?.map((p) => PATTERNS[p] ?? p).join(", ");
  if (rule.kind === "words") return `${count(s.words?.length ?? 0)} words or phrases`;
  if (rule.kind === "tools") return s.allowed?.length ? s.allowed.join(", ") : "No tool is allowed";
  return [s.max_characters && `at most ${count(s.max_characters)} characters`, s.links === false && "no links", s.images === false && "no images"].filter(Boolean).join(", ");
}

function Trial({ draft }: { draft: Draft }) {
  const [sample, setSample] = useState("");
  const { kind, action, settings } = bodyOf(draft);
  const trial = useTeamMutation<void, GuardrailTrial>({ method: "POST", path: "/guardrails/try", body: () => ({ kind, action, settings, sample }), refresh: [] });
  const found = Object.entries(trial.data?.found ?? {});
  return (
    <div className="space-y-2 rounded-md border p-3">
      <Field label="Try it" hint="The sample is not stored.">{(p) => <Textarea {...p} rows={2} maxLength={20000} value={sample} onChange={(e) => { setSample(e.target.value); trial.reset(); }} />}</Field>
      <Button type="button" size="sm" variant="outline" disabled={!sample || !!draftProblem(draft) || trial.isPending} onClick={() => trial.mutate()}>Check sample</Button>
      <div role="status" className="text-sm">
        {trial.data && (found.length === 0 ? "Nothing found." : <>
          <p>Found {found.map(([what, n]) => `${label(what).toLowerCase()}: ${count(n)}`).join(", ")}.</p>
          {trial.data.outcome === "redacted" && <p className="mt-1 font-mono text-xs break-words whitespace-pre-wrap">{trial.data.text}</p>}
        </>)}
      </div>
    </div>
  );
}

function RuleDialog({ rule, onClose }: { rule: Guardrail | null; onClose: () => void }) {
  const [draft, setDraft] = useState(() => draftOf(rule));
  const set = (change: Partial<Draft>) => setDraft((d) => ({ ...d, ...change }));
  const problem = draftProblem(draft);
  const text = draft.kind === "patterns" || draft.kind === "words";
  const save = useTeamMutation({ method: rule ? "PUT" : "POST", path: rule ? `/guardrails/${rule.id}` : "/guardrails", body: () => bodyOf(draft), refresh: ["/guardrails"], success: "Rule saved" });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto">
        <DialogHeader><DialogTitle>{rule ? `Edit ${rule.name}` : "Create rule"}</DialogTitle><DialogDescription>Rules look for patterns and do not understand text. They miss things and find things that are harmless, so start with a preview.</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); if (!problem) save.mutate(undefined, { onSuccess: onClose }); }}>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Name">{(p) => <Input {...p} required maxLength={80} value={draft.name} onChange={(e) => set({ name: e.target.value })} />}</Field>
            <Field label="Looks at">{(p) => <Select {...p} className="w-full" value={draft.kind} onChange={(e) => set({ kind: e.target.value as Draft["kind"], lines: "" })}>{Object.entries(KINDS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</Select>}</Field>
          </div>
          {draft.kind === "patterns" && (
            <fieldset className="space-y-1.5"><legend className="mb-1.5 text-sm font-medium">Data to find</legend>
              <div className="grid gap-1.5 sm:grid-cols-2">{Object.entries(PATTERNS).map(([k, v]) => (
                <label key={k} className="flex items-center gap-2 text-sm"><input type="checkbox" className="size-4 accent-foreground" checked={draft.patterns.includes(k)} onChange={(e) => set({ patterns: e.target.checked ? [...draft.patterns, k] : draft.patterns.filter((x) => x !== k) })} />{v}</label>))}</div>
            </fieldset>)}
          {draft.kind === "words" && <Field label="Words and phrases" hint="One per line. Upper and lower case count as the same, and only whole words match.">{(p) => <Textarea {...p} rows={4} value={draft.lines} onChange={(e) => set({ lines: e.target.value })} />}</Field>}
          {draft.kind === "tools" && <Field label="Allowed tools" hint="Exact names, one per line. Every other tool is refused. Empty: no tools at all.">{(p) => <Textarea {...p} rows={4} className="font-mono text-xs" value={draft.lines} onChange={(e) => set({ lines: e.target.value })} />}</Field>}
          {draft.kind === "content" && <>
            <Field label="Most characters" hint="Of all text in the request or answer. Empty: no limit.">{(p) => <Input {...p} type="number" min={1} max={100000000} value={draft.maxCharacters} onChange={(e) => set({ maxCharacters: e.target.value })} />}</Field>
            <div className="flex items-center justify-between gap-4"><Label htmlFor="links">Allow links</Label><Switch id="links" checked={draft.links} onCheckedChange={(links) => set({ links })} /></div>
            <div className="flex items-center justify-between gap-4"><Label htmlFor="images">Allow images</Label><Switch id="images" checked={draft.images} onCheckedChange={(images) => set({ images })} /></div>
          </>}
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Applies to">{(p) => <Select {...p} className="w-full" value={draft.stage} onChange={(e) => set({ stage: e.target.value as Draft["stage"] })}>{Object.entries(STAGES).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</Select>}</Field>
            <Field label="Action">{(p) => <Select {...p} className="w-full" value={bodyOf(draft).action} onChange={(e) => set({ action: e.target.value as Draft["action"] })}>{text && <option value="redact">Redact</option>}<option value="block">Block</option><option value="flag">Only record</option></Select>}</Field>
            <Field label="Mode">{(p) => <Select {...p} className="w-full" value={draft.mode} onChange={(e) => set({ mode: e.target.value as Draft["mode"] })}>{Object.entries(MODES).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</Select>}</Field>
          </div>
          {holdsAnswers({ ...draft, action: bodyOf(draft).action }) && <p className="rounded-md border border-warning/40 p-3 text-xs text-muted-foreground">Streamed answers will arrive in one piece once they are complete: what has been sent cannot be taken back, so Relay checks the whole answer first.</p>}
          {draft.kind !== "tools" && <Trial draft={draft} />}
          {problem && <p className="text-sm text-destructive">{problem}</p>}
          <DialogFooter><Button type="submit" disabled={save.isPending || !!problem}>Save rule</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function GuardrailsPage() {
  const { can } = useTeam();
  const manage = can("manage_config");
  const rules = useTeamQuery<{ days: number; rules: Guardrail[] }>("/guardrails");
  const [editing, setEditing] = useState<Guardrail | "new" | null>(null);
  const [deleting, setDeleting] = useState<Guardrail | null>(null);
  const remove = useTeamMutation<string>({ method: "DELETE", path: (id) => `/guardrails/${id}`, success: "Rule deleted", refresh: ["/guardrails"] });
  const create = manage && <Button size="sm" onClick={() => setEditing("new")}><Plus /> Create rule</Button>;
  return (
    <>
      <PageHeader title="Guardrails" description="What may go to a model and what may come back. Request logs keep which rule applied and how often, not the text it found." actions={create} />
      <Loaded query={rules}>{({ days, rules: items }) => items.length === 0
        ? <Card><EmptyState icon={ShieldCheck} title="No rules yet" action={create}>Requests and answers pass unchecked. A rule can look for sensitive data, words, tools, links or images.</EmptyState></Card>
        : <div className="space-y-4">{items.map((g) => {
          const seen = Object.entries(g.seen);
          return (
            <Card key={g.id}>
              <CardHeader title={<span className="flex flex-wrap items-center gap-2">{g.name}<Badge tone={g.mode === "enforce" ? "good" : g.mode === "preview" ? "warn" : "neutral"}>{g.mode === "enforce" ? "Enforced" : label(g.mode)}</Badge></span>}
                hint={`${STAGES[g.stage]}: ${g.action === "flag" ? "only record" : g.action}`}
                actions={manage && <>
                  <Button variant="ghost" size="icon-sm" aria-label={`Edit ${g.name}`} onClick={() => setEditing(g)}><Pencil /></Button>
                  <Button variant="ghost" size="icon-sm" aria-label={`Delete ${g.name}`} onClick={() => setDeleting(g)}><Trash2 /></Button>
                </>} />
              <div className="space-y-1 px-4 pb-4 text-sm">
                <p className="break-words"><span className="text-muted-foreground">{KINDS[g.kind]}:</span> {describe(g)}</p>
                <p className="text-xs text-muted-foreground">{seen.length === 0 ? `Found nothing in the last ${days} days.` : `Last ${days} days: ${seen.map(([what, n]) => `${label(what).toLowerCase()} in ${count(n)} request${n === 1 ? "" : "s"}`).join(", ")}.`}</p>
              </div>
            </Card>);
        })}</div>}</Loaded>
      {editing && <RuleDialog key={editing === "new" ? "new" : editing.id} rule={editing === "new" ? null : editing} onClose={() => setEditing(null)} />}
      <Confirm open={!!deleting} onOpenChange={(o) => !o && setDeleting(null)} title={`Delete ${deleting?.name}?`} action="Delete rule" pending={remove.isPending} onConfirm={() => remove.mutate(deleting!.id, { onSettled: () => setDeleting(null) })}>It stops applying to the next request. What it recorded stays in the request logs.</Confirm>
    </>
  );
}
