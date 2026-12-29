"use client";

import { Download, FileUp, History, RotateCcw } from "lucide-react";
import { useRef, useState } from "react";

import { Badge, Card, CardHeader, Field, Loaded, PageHeader } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { dateTime, label } from "@/lib/format";
import type { PolicyChange, PolicyPreview, PolicyRevision } from "@/types/api";

const SECTION: Record<PolicyChange["section"], string> = { aliases: "Routing", guardrails: "Guardrail", limits: "Rate limit", budgets: "Budget" };

/** One side of a change, short enough to read. */
export function shown(value: unknown): string {
  if (value === null || value === undefined) return "none";
  if (Array.isArray(value)) {
    if (value.length === 0) return "none";
    return value.map((v) => (v && typeof v === "object" && "model" in v ? ruleText(v as Rule) : shown(v))).join(", ");
  }
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

interface Rule { model: string; weight?: number; conditions?: Record<string, unknown> }
function ruleText(rule: Rule) {
  const extra = [rule.weight !== undefined && rule.weight !== 1 && `weight ${rule.weight}`, rule.conditions && Object.keys(rule.conditions).length > 0 && JSON.stringify(rule.conditions)].filter(Boolean);
  return extra.length ? `${rule.model} (${extra.join(", ")})` : rule.model;
}

/** The file as an object, or what is wrong with it before the server sees it. */
export function readFile(text: string): { document: unknown } | { error: string } {
  try {
    const document: unknown = JSON.parse(text);
    if (!document || typeof document !== "object" || Array.isArray(document)) return { error: "The file has to be a JSON object." };
    return { document };
  } catch {
    return { error: "This is not valid JSON." };
  }
}

function Change({ change: c }: { change: PolicyChange }) {
  return (
    <li className="px-4 py-2.5 text-sm">
      <p className="flex flex-wrap items-center gap-2">
        <Badge tone={c.change === "add" ? "good" : c.change === "remove" ? "bad" : "info"}>{label(c.change)}</Badge>
        <span className="text-muted-foreground">{SECTION[c.section]}</span><span className="min-w-0 break-words">{c.name}</span>
        {c.loosens && <Badge tone="warn">Loosens a control</Badge>}
      </p>
      {Object.keys(c.fields).length > 0 && (
        <dl className="mt-1.5 space-y-1 text-xs">{Object.entries(c.fields).map(([field, v]) => (
          <div key={field} className="flex flex-wrap gap-x-2"><dt className="text-muted-foreground">{label(field)}:</dt><dd className="min-w-0 break-words"><del className="text-muted-foreground">{shown(v.from)}</del> → <ins className="no-underline">{shown(v.to)}</ins></dd></div>))}</dl>)}
    </li>
  );
}

function save(name: string, document: unknown) {
  const url = URL.createObjectURL(new Blob([`${JSON.stringify(document, null, 2)}\n`], { type: "application/json" }));
  const link = Object.assign(window.document.createElement("a"), { href: url, download: name });
  link.click();
  URL.revokeObjectURL(url);
}

export function PolicyFilePage() {
  const { team, can } = useTeam();
  const manage = can("manage_config");
  const revisions = useTeamQuery<PolicyRevision[]>("/policy/revisions");
  const [text, setText] = useState("");
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const picker = useRef<HTMLInputElement>(null);
  const preview = useTeamMutation<unknown, PolicyPreview>({ path: "/policy/preview", body: (document) => ({ document }), refresh: [] });
  const apply = useTeamMutation<unknown, { changes: number }>({
    path: "/policy/apply", body: (document) => ({ document, base_version: preview.data?.base_version, note }), success: "Policy applied",
    refresh: ["/policy", "/routing", "/guardrails", "/budgets", "/rate-limits"],
  });
  const fetched = useTeamMutation<string, unknown>({ method: "GET", path: (path) => path, refresh: [] });

  const edit = (value: string) => { setText(value); setProblem(null); preview.reset(); };
  const look = (value: string) => {
    const read = readFile(value);
    if ("error" in read) { setProblem(read.error); preview.reset(); return; }
    setProblem(null);
    preview.mutate(read.document);
  };
  const load = (value: string) => { setText(value); look(value); };
  const found = preview.data;
  return (
    <>
      <PageHeader title="Policy file" description="Routing, guardrails, team limits and budgets as one JSON file, to review, keep under version control or bring to another team. It never holds a credential."
        actions={<Button size="sm" variant="outline" disabled={fetched.isPending} onClick={() => fetched.mutate("/policy", { onSuccess: (document) => save(`relay-policy-${team.slug}.json`, document) })}><Download /> Export</Button>} />
      <div className="space-y-4">
        <Card>
          <CardHeader title="Import" hint="Nothing changes until you have seen the changes and applied them." actions={<>
            <input ref={picker} type="file" accept="application/json,.json" className="sr-only" aria-label="Policy file" tabIndex={-1} onChange={async (e) => { const file = e.target.files?.[0]; e.target.value = ""; if (!file) return; if (file.size > 2_000_000) setProblem("The file is larger than 2 MB."); else load(await file.text()); }} />
            <Button size="sm" variant="outline" onClick={() => picker.current?.click()}><FileUp /> Choose file</Button></>} />
          <div className="space-y-3 px-4 pb-4">
            <Field label="Policy as JSON" hint="A section that is left out stays as it is. A section that is there is complete: what it does not list is removed." error={problem ?? undefined}>{(p) => <Textarea {...p} rows={8} spellCheck={false} className="max-h-96 font-mono text-xs" value={text} onChange={(e) => edit(e.target.value)} />}</Field>
            <Button size="sm" disabled={!text.trim() || preview.isPending} onClick={() => look(text)}>Preview changes</Button>
          </div>
          {found && (
            <div className="border-t" role="status">
              {found.problems.length > 0 && <div className="px-4 py-3 text-sm text-destructive"><p className="font-medium">This file cannot be applied here</p><ul className="mt-1 list-disc space-y-1 pl-5">{found.problems.map((p) => <li key={p}>{p}</li>)}</ul></div>}
              {found.warnings.length > 0 && <ul className="list-disc space-y-1 py-3 pr-4 pl-9 text-sm text-warning">{found.warnings.map((w) => <li key={w}>{w}</li>)}</ul>}
              {found.changes.length === 0 ? <p className="px-4 py-3 text-sm text-muted-foreground">The file says what is already set.</p> : <ul className="divide-y border-t">{found.changes.map((c) => <Change key={`${c.section}/${c.name}`} change={c} />)}</ul>}
              {manage && found.changes.length > 0 && found.problems.length === 0 && (
                <form className="flex flex-wrap items-end gap-3 border-t p-4" onSubmit={(e) => { e.preventDefault(); const read = readFile(text); if ("document" in read) apply.mutate(read.document, { onSuccess: () => { edit(""); setNote(""); } }); }}>
                  <Field label="Note" className="min-w-48 flex-1">{(p) => <Input {...p} maxLength={300} value={note} onChange={(e) => setNote(e.target.value)} />}</Field>
                  <Button type="submit" disabled={apply.isPending}>Apply {found.changes.length} change{found.changes.length === 1 ? "" : "s"}</Button>
                </form>)}
            </div>)}
        </Card>
        <Card>
          <CardHeader title="Revisions" hint="Every import keeps the state before and after it, up to 100. To go back, restore one and apply it." />
          <Loaded query={revisions}>{(rows) => rows.length === 0 ? <p className="flex items-center gap-2 px-4 pb-5 text-sm text-muted-foreground"><History className="size-4" aria-hidden />Nothing has been imported yet.</p> : (
            <ul className="divide-y pb-1 text-sm">{rows.map((r) => (
              <li key={r.number} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2">
                <span className="w-10 tabular-nums">{r.number}</span><span className="min-w-0 flex-1 break-words">{r.note || <span className="text-muted-foreground">No note</span>}</span>
                <span className="text-xs text-muted-foreground">{r.created_by && `${r.created_by}, `}{dateTime(r.created_at)}</span>
                <Button size="sm" variant="ghost" disabled={fetched.isPending} aria-label={`Restore revision ${r.number}`} onClick={() => fetched.mutate(`/policy/revisions/${r.number}`, { onSuccess: (document) => { load(JSON.stringify(document, null, 2)); setNote(`Back to revision ${r.number}`); window.scrollTo({ top: 0 }); } })}><RotateCcw /> Restore</Button>
              </li>))}</ul>)}</Loaded>
        </Card>
      </div>
    </>
  );
}
