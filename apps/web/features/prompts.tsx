"use client";

import type { ColumnDef } from "@tanstack/react-table";
import { ArrowLeft, FileText, Plus, Trash2, Undo2 } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Badge, Card, CardHeader, CodeBlock, Confirm, EmptyState, Field, Loaded, PageHeader, Select } from "@/components/common";
import { DataTable } from "@/components/data-table";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { Experiments } from "@/features/experiments";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { count, dateTime, duration, money, percent } from "@/lib/format";
import { type Content, type Line, type Value, valueOf, type Variable, type VariableType, withVariables } from "@/lib/prompts";
import { cn } from "@/lib/utils";

export interface PromptLabel {
  label: string; version: number; previous_version: number | null; updated_at: string;
  split: { candidate_version: number; percent: number; started_at: string } | null;
}
export interface PromptSummary {
  id: string; name: string; description: string; latest_version: number; has_draft: boolean; archived: boolean;
  updated_at: string; labels: PromptLabel[];
}
interface PromptDetail extends PromptSummary {
  draft: Content | null; draft_revision: number;
  versions: { version: number; note: string; created_at: string; author: string | null }[];
}
interface Side {
  version: number;
  result: {
    requests: number; identities: number; success_rate: number; success_interval: [number, number] | null; enough: boolean;
    latency_ms: { mean: number | null; margin: number | null }; cost_micro: { mean: number | null; margin: number | null };
  } | null;
}

const NAME = "[a-z0-9][a-z0-9\\-]{0,59}";
const LABEL_NAME = "[a-z0-9][a-z0-9\\-]{0,39}";
const TYPES: VariableType[] = ["string", "integer", "number", "boolean", "choice"];
const EMPTY: Content = { messages: [{ role: "system", content: "You answer questions about {{product}}." }, { role: "user", content: "{{question}}" }], variables: { product: { type: "string" }, question: { type: "string" } } };

function VariableRow({ name, kind, onChange }: { name: string; kind: Variable; onChange: (kind: Variable) => void }) {
  const [typed, setTyped] = useState(kind.default === undefined ? "" : String(kind.default));
  const [options, setOptions] = useState(kind.options?.join(", ") ?? "");
  const set = (next: Variable, text = typed) => {
    const value = text === "" ? undefined : valueOf(next, text);
    onChange({ ...next, default: value });
  };
  const misfit = typed !== "" && valueOf(kind, typed) === undefined;
  return (
    <div className="grid gap-2 py-3 sm:grid-cols-[8rem_7rem_1fr_1fr]">
      <code className="self-center truncate text-xs" title={name}>{name}</code>
      <Select aria-label={`Type of ${name}`} value={kind.type} onChange={(e) => set({ type: e.target.value as VariableType, description: kind.description })}>{TYPES.map((t) => <option key={t}>{t}</option>)}</Select>
      <Input className="h-8" aria-label={`Default of ${name}`} aria-invalid={misfit} placeholder="Default (none: required)" value={typed} onChange={(e) => { setTyped(e.target.value); set(kind, e.target.value); }} />
      {kind.type === "choice"
        ? <Input className="h-8" aria-label={`Options of ${name}`} placeholder="Options, comma separated" value={options} onChange={(e) => { setOptions(e.target.value); set({ ...kind, options: e.target.value.split(",").map((o) => o.trim()).filter(Boolean) }); }} />
        : <Input className="h-8" aria-label={`Description of ${name}`} placeholder="Description" maxLength={200} value={kind.description ?? ""} onChange={(e) => set({ ...kind, description: e.target.value || undefined })} />}
    </div>
  );
}

function Editor({ value, onChange, disabled }: { value: Content; onChange: (value: Content) => void; disabled?: boolean }) {
  const lines = (messages: Line[]) => onChange(withVariables(messages, value.variables));
  const at = (i: number, change: Partial<Line>) => lines(value.messages.map((m, n) => (n === i ? { ...m, ...change } : m)));
  const names = Object.keys(value.variables);
  return (
    <fieldset disabled={disabled} className="min-w-0 space-y-4">
      {value.messages.map((m, i) => (
        <div key={i} className="space-y-2">
          <div className="flex items-center gap-2">
            <Select aria-label={`Role of message ${i + 1}`} value={m.role} onChange={(e) => at(i, { role: e.target.value as Line["role"] })}><option>system</option><option>user</option><option>assistant</option></Select>
            {value.messages.length > 1 && <Button type="button" variant="ghost" size="icon-sm" aria-label={`Remove message ${i + 1}`} onClick={() => lines(value.messages.filter((_, n) => n !== i))}><Trash2 /></Button>}
          </div>
          <Textarea aria-label={`Message ${i + 1}`} className="font-mono text-xs md:text-xs" value={m.content} onChange={(e) => at(i, { content: e.target.value })} />
        </div>
      ))}
      <Button type="button" variant="outline" size="sm" onClick={() => lines([...value.messages, { role: "user", content: "" }])}><Plus /> Add message</Button>
      <div>
        <p className="text-sm font-medium">Variables</p>
        <p className="text-xs text-muted-foreground">Write <code>{"{{name}}"}</code> in a message to add one. Values are put in as they are and never read as a template.</p>
        <div className="divide-y">{names.map((name) => <VariableRow key={name} name={name} kind={value.variables[name]!} onChange={(kind) => onChange({ ...value, variables: { ...value.variables, [name]: kind } })} />)}</div>
      </div>
    </fieldset>
  );
}

function TryOut({ content }: { content: Content }) {
  const [typed, setTyped] = useState<Record<string, string>>({});
  const render = useTeamMutation<void, { messages: Line[] }>({
    path: "/prompts/preview", refresh: ["/none"],
    body: () => ({
      content,
      variables: Object.fromEntries(Object.entries(content.variables).flatMap(([name, kind]): [string, Value][] => {
        const text = typed[name];
        return text === undefined || (text === "" && kind.default !== undefined) ? [] : [[name, valueOf(kind, text) ?? text]];
      })),
    }),
  });
  return (
    <Card>
      <CardHeader title="Preview" hint="Rendered by the gateway. Nothing is sent to a provider or kept." />
      <form className="space-y-3 px-4 pb-4" onSubmit={(e) => { e.preventDefault(); render.mutate(); }}>
        {Object.entries(content.variables).map(([name, kind]) => (
          <Field key={name} label={name} hint={kind.description}>{(p) => kind.type === "choice"
            ? <Select {...p} className="w-full" value={typed[name] ?? ""} onChange={(e) => setTyped({ ...typed, [name]: e.target.value })}><option value="">{kind.default === undefined ? "Choose" : `Default: ${String(kind.default)}`}</option>{kind.options?.map((o) => <option key={o}>{o}</option>)}</Select>
            : <Input {...p} className="h-8" placeholder={kind.default === undefined ? "Required" : String(kind.default)} value={typed[name] ?? ""} onChange={(e) => setTyped({ ...typed, [name]: e.target.value })} />}</Field>
        ))}
        <Button size="sm" variant="outline" disabled={render.isPending}>Show messages</Button>
        {render.data && <ol className="space-y-2" aria-label="Rendered messages">{render.data.messages.map((m, i) => <li key={i} className="rounded-md border p-3 text-sm"><p className="text-xs text-muted-foreground">{m.role}</p><p className="break-words whitespace-pre-wrap">{m.content}</p></li>)}</ol>}
      </form>
    </Card>
  );
}

/** The parent gives a new key when the stored draft changed, so this starts from what is stored. */
function Draft({ prompt: p, start }: { prompt: PromptDetail; start: Content }) {
  const { can } = useTeam();
  const edit = can("use_playground") && !p.archived;
  const [content, setContent] = useState<Content>(start);
  const [note, setNote] = useState("");
  const path = `/prompts/${p.id}`;
  const dirty = JSON.stringify(content) !== JSON.stringify(start);
  const save = useTeamMutation<void, { revision: number }>({ method: "PUT", path: `${path}/draft`, body: () => ({ content, revision: p.draft_revision }), success: "Draft saved", refresh: ["/prompts"] });
  const publish = useTeamMutation<number, { version: number }>({ path: `${path}/versions`, body: (revision) => ({ revision, note }), success: "Version published", refresh: ["/prompts"] });
  const publishAll = async () => {
    // Saving first keeps what is published and what was on the screen the same.
    const saved = dirty || !p.has_draft ? await save.mutateAsync().catch(() => null) : { revision: p.draft_revision };
    if (saved) publish.mutate(saved.revision);
  };
  return (
    <div className="grid items-start gap-4 lg:grid-cols-[1fr_22rem]">
      <Card>
        <CardHeader title={p.has_draft ? "Draft" : p.latest_version ? `Based on version ${p.latest_version}` : "Draft"} hint="Requests never get a draft. Publishing makes it a version that cannot change any more." />
        <div className="space-y-4 px-4 pb-4">
          <Editor value={content} onChange={setContent} disabled={!edit} />
          {edit && (
            <div className="flex flex-wrap items-end gap-2 border-t pt-4">
              <Field label="What changed" className="min-w-48 flex-1">{(f) => <Input {...f} className="h-8" maxLength={300} placeholder="Optional note" value={note} onChange={(e) => setNote(e.target.value)} />}</Field>
              <Button size="sm" variant="outline" disabled={!dirty || save.isPending} onClick={() => save.mutate()}>Save draft</Button>
              <Button size="sm" disabled={save.isPending || publish.isPending || (!dirty && !p.has_draft)} onClick={publishAll}>Publish version {p.latest_version + 1}</Button>
            </div>
          )}
        </div>
      </Card>
      <TryOut content={content} />
    </div>
  );
}

function Edit({ prompt: p }: { prompt: PromptDetail }) {
  const latest = useTeamQuery<{ content: Content }>(`/prompts/${p.id}/versions/${p.latest_version}`, { enabled: !p.draft && p.latest_version > 0 });
  if (p.draft) return <Draft key={p.draft_revision} prompt={p} start={{ messages: p.draft.messages, variables: p.draft.variables }} />;
  return <Loaded query={latest}>{(v) => <Draft key={`v${p.latest_version}`} prompt={p} start={v.content} />}</Loaded>;
}

function Versions({ prompt: p }: { prompt: PromptDetail }) {
  const [from, setFrom] = useState(String(Math.max(1, p.latest_version - 1)));
  const [to, setTo] = useState(String(p.latest_version));
  const lines = useTeamQuery<{ kind: "same" | "added" | "removed"; text: string }[]>(`/prompts/${p.id}/diff?from=${from}${to ? `&to=${to}` : ""}`, { enabled: p.latest_version > 0 });
  if (!p.versions.length) return <Card><EmptyState icon={FileText} title="No version yet">Publish the draft to make one.</EmptyState></Card>;
  const options = p.versions.map((v) => <option key={v.version} value={v.version}>Version {v.version}</option>);
  return (
    <div className="grid items-start gap-4 lg:grid-cols-2">
      <Card>
        <CardHeader title="Versions" />
        <ul className="divide-y">{p.versions.map((v) => (
          <li key={v.version} className="px-4 py-3 text-sm">
            <p className="flex flex-wrap items-center gap-2"><span className="font-medium">Version {v.version}</span>{p.labels.filter((l) => l.version === v.version).map((l) => <Badge key={l.label} tone="good">{l.label}</Badge>)}<Link className="ml-auto text-xs text-primary hover:underline" href={`/app/requests?prompt_id=${p.id}&prompt_version=${v.version}`}>Requests</Link></p>
            <p className="text-xs text-muted-foreground">{dateTime(v.created_at)}{v.author && `, ${v.author}`}</p>
            {v.note && <p className="mt-1 break-words">{v.note}</p>}
          </li>
        ))}</ul>
      </Card>
      <Card>
        <CardHeader title="Compare" />
        <div className="flex flex-wrap items-center gap-2 px-4 pb-3 text-sm">
          <Select aria-label="From" value={from} onChange={(e) => setFrom(e.target.value)}>{options}</Select> to
          <Select aria-label="To" value={to} onChange={(e) => setTo(e.target.value)}>{p.has_draft && <option value="">Draft</option>}{options}</Select>
        </div>
        <Loaded query={lines}>{(found) => (
          <pre className="overflow-x-auto border-t p-4 text-xs leading-relaxed whitespace-pre-wrap" aria-label="Differences">{found.map((l, i) => (
            <span key={i} className={cn("block", l.kind === "added" && "bg-success/10 text-success", l.kind === "removed" && "bg-destructive/10 text-destructive")}>{{ same: "  ", added: "+ ", removed: "- " }[l.kind]}{l.text}</span>
          ))}</pre>
        )}</Loaded>
      </Card>
    </div>
  );
}

const range = (v: { mean: number | null; margin: number | null }, show: (n: number) => string) => (v.mean == null ? "–" : `${show(v.mean)}${v.margin == null ? "" : ` ± ${show(v.margin)}`}`);

function Split({ promptId, label: l, onStop, onPromote, manage }: { promptId: string; label: PromptLabel; onStop: () => void; onPromote: () => void; manage: boolean }) {
  const query = useTeamQuery<{ few: number; sides: Record<"control" | "candidate", Side> }>(`/prompts/${promptId}/labels/${l.label}/split`, { refetchInterval: 15_000 });
  return (
    <Loaded query={query}>{({ sides, few }) => (
      <div className="space-y-3 border-t p-4">
        <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Versions compared">
          <table className="w-full text-sm">
            <thead className="text-left text-xs text-muted-foreground"><tr><th className="pr-4 pb-2 font-normal">Version</th><th className="pr-4 pb-2 font-normal">Requests</th><th className="pr-4 pb-2 font-normal">Answered</th><th className="pr-4 pb-2 font-normal">Time</th><th className="pb-2 font-normal">Cost each</th></tr></thead>
            <tbody>{(["control", "candidate"] as const).map((name) => {
              const { version, result: r } = sides[name];
              return (
                <tr key={name} className="border-t tabular-nums">
                  <td className="py-2 pr-4">{version} <span className="text-xs text-muted-foreground">{name}</span></td>
                  <td className="py-2 pr-4">{r ? `${count(r.requests)} from ${count(r.identities)}` : 0}</td>
                  <td className="py-2 pr-4">{r ? <>{percent(r.success_rate)}{r.success_interval && <span className="text-xs text-muted-foreground"> ({percent(r.success_interval[0], 0)} to {percent(r.success_interval[1], 0)})</span>}</> : "–"}</td>
                  <td className="py-2 pr-4">{r ? range(r.latency_ms, duration) : "–"}</td>
                  <td className="py-2">{r ? range(r.cost_micro, (n) => money(Math.round(n))) : "–"}</td>
                </tr>
              );
            })}</tbody>
          </table>
        </div>
        <p className="text-xs text-muted-foreground">Ranges are 95% intervals.{Object.values(sides).some((s) => !s.result?.enough) && ` With fewer than ${few} requests on a side, differences mean nothing yet.`} Requests without an end user or a session get version {sides.control.version} and are not counted.</p>
        {manage && <div className="flex gap-2"><Button size="sm" variant="outline" onClick={onStop}>Stop the split</Button><Button size="sm" variant="outline" onClick={onPromote}>Use version {sides.candidate.version} for everybody</Button></div>}
      </div>
    )}</Loaded>
  );
}

function Labels({ prompt: p }: { prompt: PromptDetail }) {
  const { can } = useTeam();
  const manage = can("manage_config") && !p.archived;
  const [name, setName] = useState("production");
  const [version, setVersion] = useState(String(p.latest_version));
  const [candidate, setCandidate] = useState("");
  const [share, setShare] = useState("10");
  const [removing, setRemoving] = useState<string | null>(null);
  const path = `/prompts/${p.id}/labels`;
  const set = useTeamMutation<{ label: string; version: number; split?: { candidate_version: number; percent: number } }>({ method: "PUT", path: (v) => `${path}/${v.label}`, body: ({ version: to, split }) => ({ version: to, split: split ?? null }), success: "Label changed", refresh: ["/prompts"] });
  const back = useTeamMutation<string>({ path: (label) => `${path}/${label}/rollback`, success: "Rolled back", refresh: ["/prompts"] });
  const remove = useTeamMutation<string>({ method: "DELETE", path: (label) => `${path}/${label}`, success: "Label removed", refresh: ["/prompts"] });
  if (!p.versions.length) return <Card><EmptyState icon={FileText} title="No version yet">A label points to a published version.</EmptyState></Card>;
  const options = p.versions.map((v) => <option key={v.version} value={v.version}>Version {v.version}</option>);
  return (
    <div className="grid items-start gap-4 lg:grid-cols-[1fr_22rem]">
      <div className="space-y-4">
        {p.labels.length === 0 && <Card><EmptyState icon={FileText} title="No label yet">Requests can ask for a label instead of a version. Without either they get <code>production</code>.</EmptyState></Card>}
        {p.labels.map((l) => (
          <Card key={l.label}>
            <div className="flex flex-wrap items-center gap-2 p-4 text-sm">
              <Badge tone="good">{l.label}</Badge>
              <span>Version {l.version}{l.split && `, and version ${l.split.candidate_version} for ${l.split.percent}%`}</span>
              <span className="text-xs text-muted-foreground">since {dateTime(l.updated_at)}</span>
              {manage && <span className="ml-auto flex gap-1">
                {l.previous_version && <Button size="sm" variant="outline" disabled={back.isPending} onClick={() => back.mutate(l.label)}><Undo2 /> Back to version {l.previous_version}</Button>}
                <Button size="icon-sm" variant="ghost" aria-label={`Remove ${l.label}`} onClick={() => setRemoving(l.label)}><Trash2 /></Button>
              </span>}
            </div>
            {l.split && <Split promptId={p.id} label={l} manage={manage} onStop={() => set.mutate({ label: l.label, version: l.version })} onPromote={() => set.mutate({ label: l.label, version: l.split!.candidate_version })} />}
          </Card>
        ))}
      </div>
      {manage && (
        <Card>
          <CardHeader title="Point a label" hint="Applies to the next request." />
          <form className="space-y-4 px-4 pb-4" onSubmit={(e) => { e.preventDefault(); set.mutate({ label: name, version: Number(version), ...(candidate ? { split: { candidate_version: Number(candidate), percent: Number(share) } } : {}) }); }}>
            <Field label="Label">{(f) => <Input {...f} required pattern={LABEL_NAME} className="h-8" value={name} onChange={(e) => setName(e.target.value)} />}</Field>
            <Field label="Version">{(f) => <Select {...f} className="w-full" value={version} onChange={(e) => setVersion(e.target.value)}>{options}</Select>}</Field>
            <Field label="Try another version on some users" hint="Off unless you choose one. The same end user, or else session, always gets the same version.">{(f) => <Select {...f} className="w-full" value={candidate} onChange={(e) => setCandidate(e.target.value)}><option value="">No</option>{options}</Select>}</Field>
            {candidate && <Field label="Share in percent">{(f) => <Input {...f} type="number" min={1} max={99} required className="h-8" value={share} onChange={(e) => setShare(e.target.value)} />}</Field>}
            <Button size="sm" disabled={set.isPending || candidate === version}>Set label</Button>
          </form>
        </Card>
      )}
      <Confirm open={!!removing} onOpenChange={(open) => !open && setRemoving(null)} title={`Remove ${removing}?`} action="Remove label" pending={remove.isPending} onConfirm={() => removing && remove.mutate(removing, { onSettled: () => setRemoving(null) })}>Requests that ask for it are refused from then on.</Confirm>
    </div>
  );
}

function Usage({ prompt: p }: { prompt: PromptDetail }) {
  const latest = useTeamQuery<{ content: Content }>(`/prompts/${p.id}/versions/${p.latest_version}`, { enabled: p.latest_version > 0 });
  const kinds = Object.entries(latest.data?.content.variables ?? {}).filter(([, v]) => v.default === undefined);
  const example = (v: Variable): Value => (v.type === "choice" ? v.options![0]! : v.type === "boolean" ? true : v.type === "string" ? "..." : 1);
  const prompt = { name: p.name, label: p.labels[0]?.label ?? "production", variables: Object.fromEntries(kinds.map(([name, v]) => [name, example(v)])) };
  const python = `client.chat.completions.create(\n    model="relay/auto",\n    messages=[],  # what follows the prompt, if anything\n    extra_body={"relay": {"prompt": ${JSON.stringify(prompt).replaceAll("true", "True")}}},\n)`;
  return <Card className="space-y-3 p-4"><p className="text-sm">The rendered messages come before those of the request. The answer names the version in <code>x-relay-prompt</code>. To keep a version for good, send <code>version</code> instead of <code>label</code>.</p><CodeBlock title="OpenAI SDK for Python" code={python} /></Card>;
}

function PromptView({ id, onClose }: { id: string; onClose: () => void }) {
  const { can } = useTeam();
  const query = useTeamQuery<PromptDetail>(`/prompts/${id}`);
  const archive = useTeamMutation<boolean>({ method: "PATCH", path: `/prompts/${id}`, body: (archived) => ({ archived }), success: (archived) => (archived ? "Prompt archived" : "Prompt restored"), refresh: ["/prompts"] });
  const [copying, setCopying] = useState(false);
  return (
    <Loaded query={query}>{(p) => (
      <>
        <PageHeader title={p.name} description={p.description || undefined} actions={<>
          <Button size="sm" variant="ghost" onClick={onClose}><ArrowLeft /> All prompts</Button>
          {can("use_playground") && <Button size="sm" variant="outline" onClick={() => setCopying(true)}>Clone</Button>}
          {can("manage_config") && <Button size="sm" variant="outline" disabled={archive.isPending} onClick={() => archive.mutate(!p.archived)}>{p.archived ? "Restore" : "Archive"}</Button>}
        </>} />
        {p.archived && <p className="mb-4 rounded-md border p-3 text-sm">Archived. Requests that name this prompt are refused.</p>}
        <Tabs defaultValue="edit">
          <TabsList className="max-w-full overflow-x-auto"><TabsTrigger value="edit">Edit</TabsTrigger><TabsTrigger value="versions">Versions</TabsTrigger><TabsTrigger value="labels">Labels</TabsTrigger><TabsTrigger value="use">Use</TabsTrigger></TabsList>
          <TabsContent value="edit" className="pt-2"><Edit prompt={p} /></TabsContent>
          <TabsContent value="versions" className="pt-2"><Versions key={p.latest_version} prompt={p} /></TabsContent>
          <TabsContent value="labels" className="pt-2"><Labels key={p.latest_version} prompt={p} /></TabsContent>
          <TabsContent value="use" className="pt-2"><Usage prompt={p} /></TabsContent>
        </Tabs>
        <NewPrompt open={copying} onOpenChange={setCopying} from={p} />
      </>
    )}</Loaded>
  );
}

function NewPrompt({ open, onOpenChange, from }: { open: boolean; onOpenChange: (open: boolean) => void; from?: PromptSummary }) {
  const router = useRouter();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const create = useTeamMutation<void, { id: string }>({ path: from ? `/prompts/${from.id}/clone` : "/prompts", body: () => (from ? { name } : { name, description, draft: EMPTY }), refresh: ["/prompts"] });
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader><DialogTitle>{from ? `Clone ${from.name}` : "New prompt"}</DialogTitle><DialogDescription>{from ? "Its draft, or else its latest version, becomes the draft of a new prompt." : "Requests name it, so the name cannot be changed later."}</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={async (e) => {
          e.preventDefault();
          const made = await create.mutateAsync().catch(() => null);
          if (!made) return;
          onOpenChange(false);
          setName("");
          router.push(`/app/prompts?id=${made.id}`);
        }}>
          <Field label="Name" hint="Small letters, digits and hyphens">{(p) => <Input {...p} required pattern={NAME} placeholder="support-answer" value={name} onChange={(e) => setName(e.target.value)} />}</Field>
          {!from && <Field label="Description">{(p) => <Input {...p} maxLength={300} value={description} onChange={(e) => setDescription(e.target.value)} />}</Field>}
          <DialogFooter><Button disabled={create.isPending}>{from ? "Clone" : "Create"}</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

const COLUMNS: ColumnDef<PromptSummary, unknown>[] = [
  { accessorKey: "name", header: "Name", cell: ({ row: { original: p } }) => <span className="font-medium">{p.name}{p.archived && <Badge className="ml-2">Archived</Badge>}</span> },
  { id: "labels", header: "Labels", enableSorting: false, cell: ({ row: { original: p } }) => <span className="flex flex-wrap gap-1">{p.labels.map((l) => <Badge key={l.label} tone={l.split ? "info" : "good"}>{l.label}: {l.version}{l.split && ` / ${l.split.candidate_version}`}</Badge>)}</span> },
  { accessorKey: "latest_version", header: "Versions", meta: { align: "right" } },
  { id: "draft", header: "Draft", enableSorting: false, cell: ({ row }) => (row.original.has_draft ? "Yes" : "–") },
  { accessorKey: "updated_at", header: "Changed", cell: ({ row }) => <span className="text-muted-foreground tabular-nums">{dateTime(row.original.updated_at)}</span> },
];

export function PromptsPage() {
  const { can } = useTeam();
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const prompts = useTeamQuery<PromptSummary[]>("/prompts");
  const [creating, setCreating] = useState(false);
  const id = params.get("id");
  if (id) return <PromptView key={id} id={id} onClose={() => router.push(pathname)} />;
  const button = can("use_playground") && <Button size="sm" onClick={() => setCreating(true)}><Plus /> New prompt</Button>;
  return (
    <>
      <PageHeader title="Prompts" description="Templates with versions that never change, used by name." actions={button} />
      <Tabs value={params.get("tab") ?? "prompts"} onValueChange={(tab) => router.replace(`${pathname}?tab=${tab}`)}>
        <TabsList><TabsTrigger value="prompts">Prompts</TabsTrigger><TabsTrigger value="experiments">Experiments</TabsTrigger></TabsList>
        <TabsContent value="prompts" className="pt-2">
          <Card><Loaded query={prompts}>{(rows) => <DataTable columns={COLUMNS} rows={rows} rowId={(p) => p.id} rowLabel={(p) => `Open ${p.name}`} onRowClick={(p) => router.push(`${pathname}?id=${p.id}`)} empty={<EmptyState icon={FileText} title="No prompts yet" action={button}>Keep a prompt here instead of in your code, and change it without a release.</EmptyState>} />}</Loaded></Card>
        </TabsContent>
        <TabsContent value="experiments" className="pt-2"><Experiments prompts={prompts.data ?? []} /></TabsContent>
      </Tabs>
      <NewPrompt open={creating} onOpenChange={setCreating} />
    </>
  );
}
