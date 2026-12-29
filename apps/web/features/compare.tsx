"use client";

import { useQueryClient } from "@tanstack/react-query";
import { Plus, Send, Square, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { ImageInput, useImages } from "@/components/image-input";
import { Badge, Card, CopyButton, Definition, Field, Select, SimulatedBadge, ToolCalls } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { useTeam, useTeamQuery } from "@/hooks/use-session";
import { count, duration, label, money, plural } from "@/lib/format";
import { imageTokens } from "@/lib/images";
import { requestBody } from "@/lib/snippets";
import { type ChatResult, sendChat } from "@/lib/stream";
import type { Model, Policy, Provider } from "@/types/api";

export const MAX_COLUMNS = 4;

interface Column { id: number; model: string; text: string; busy: boolean; result?: ChatResult }

/** The most one request can cost: the prompt, roughly counted, its images, and a full-length answer. */
export function upperBound(model: Pick<Model, "price"> | undefined, chars: number, maxTokens: number, images = 0): number | null {
  const p = model?.price;
  if (!p) return null;
  const input = Math.ceil(chars / 4) + 8 + images;
  const long = p.long_context_threshold != null && input > p.long_context_threshold;
  const [i, o] = long ? [p.long_input_micro_per_mtok ?? p.input_micro_per_mtok, p.long_output_micro_per_mtok ?? p.output_micro_per_mtok] : [p.input_micro_per_mtok, p.output_micro_per_mtok];
  return Math.ceil((input * i + maxTokens * o) / 1e6);
}

function Answer({ column: c, name }: { column: Column; name: string }) {
  const r = c.result;
  const m = r?.meta;
  const state = c.busy ? "Answering" : r?.error ? "Failed" : r?.cancelled ? "Cancelled" : r ? "Finished" : "Not run yet";
  const requested = c.model.startsWith("relay/");
  return (
    <>
      <div className="flex h-9 items-center justify-between gap-2 border-b px-3 text-xs"><span className="text-muted-foreground" role="status">{state}</span><span className="flex items-center gap-1">{m?.simulated && <SimulatedBadge />}{c.text && !c.busy && <CopyButton text={c.text} label={`Copy the answer of ${name}`} />}</span></div>
      <div className="h-72 overflow-y-auto p-3 text-sm leading-relaxed" tabIndex={0} aria-label={`Answer of ${name}`} aria-busy={c.busy}>
        <p className="break-words whitespace-pre-wrap" data-testid="compare-answer">{c.text}{c.busy && <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-primary align-text-bottom" aria-hidden />}</p>
        {r?.toolCalls && <ToolCalls calls={r.toolCalls} />}
        {r?.error && <p role="alert" className="mt-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 break-words text-destructive">{r.error.message}</p>}
      </div>
      <div className="border-t p-3 text-xs">
        <Definition className="gap-y-1.5 text-xs" items={[
          ["Answered by", m?.provider ? `${m.provider}/${m.model}` : "–"],
          ["First token", duration(m?.ttft_ms)],
          ["Total time", duration(m?.latency_ms)],
          ["Input tokens", count(r?.usage?.prompt_tokens)],
          ["Output tokens", count(r?.usage?.completion_tokens)],
          ["Total tokens", count(r?.usage?.total_tokens)],
          ["Cost", m ? <span key="c">{money(Math.round(Number(m.cost_usd) * 1e6))}{m.cost_status === "estimated" && " (estimated)"}</span> : "–"],
          ["Finish reason", label(r?.finish)],
        ]} />
        {requested && m && m.fallback_count > 0 && <p className="mt-2"><Badge tone="info">Fallback used</Badge></p>}
        {(m?.request_id ?? r?.requestId) && <Link href={`/app/requests?id=${m?.request_id ?? r?.requestId}`} className="mt-2.5 inline-block text-primary hover:underline">Inspect the request</Link>}
        {r?.raw !== undefined && <details className="mt-2"><summary className="cursor-pointer text-muted-foreground">Raw response</summary><pre className="mt-2 max-h-60 overflow-auto rounded-md border bg-secondary/50 p-2 font-mono text-[11px]" tabIndex={0}>{JSON.stringify(r.raw, null, 2)}</pre></details>}
      </div>
    </>
  );
}

/** The same prompt to several models. Nothing is kept: leaving the page forgets it. */
export function Compare() {
  const { team } = useTeam();
  const client = useQueryClient();
  const providers = useTeamQuery<Provider[]>("/providers");
  const policies = useTeamQuery<Policy[]>("/routing/policies");
  const [columns, setColumns] = useState<Column[]>([{ id: 1, model: "", text: "", busy: false }, { id: 2, model: "", text: "", busy: false }]);
  const [system, setSystem] = useState("");
  const [prompt, setPrompt] = useState("");
  const [customTemperature, setCustomTemperature] = useState(false);
  const [temperature, setTemperature] = useState(0.7);
  const [maxTokens, setMaxTokens] = useState(512);
  const [stream, setStream] = useState(true);
  const [policiesToo, setPoliciesToo] = useState(false);
  const attached = useImages();
  const running = useRef(new Map<number, AbortController>());
  useEffect(() => { const open = running.current; return () => open.forEach((c) => c.abort()); }, []);

  const models = new Map<string, Model>((providers.data ?? []).filter((p) => p.enabled).flatMap((p) => p.models.filter((m) => m.enabled && m.kind === "chat").map((m) => [`${p.slug}/${m.upstream_id}`, m] as const)));
  const aliases = policiesToo ? (policies.data ?? []).filter((p) => p.enabled).map((p) => p.alias) : [];
  const refs = [...models.keys()];
  // Until something is chosen, the first columns show the first models.
  const modelOf = (c: Column) => c.model || refs[columns.indexOf(c) % Math.max(1, refs.length)] || "";
  const update = (id: number, change: Partial<Column>) => setColumns((old) => old.map((c) => (c.id === id ? { ...c, ...change } : c)));
  const busy = columns.some((c) => c.busy);
  const ready = (prompt.trim() !== "" || attached.images.length > 0) && !busy && columns.length > 0 && columns.every((c) => modelOf(c));
  const { images } = attached;
  const bounds = columns.map((c) => { const m = models.get(modelOf(c)); return upperBound(m, system.length + prompt.length, maxTokens, images.reduce((sum, i) => sum + imageTokens(m?.image_rule, i), 0)); });
  // Images go to every column that can take them, so each destination is named before sending.
  const blind = (c: Column) => images.length > 0 && models.get(modelOf(c))?.supports_vision === false;
  const receivers = columns.filter((c) => !blind(c)).map(modelOf);
  const unknown = bounds.filter((b) => b == null).length;
  const total = bounds.reduce<number>((sum, b) => sum + (b ?? 0), 0);

  const run = async () => {
    if (!ready) return;
    const started = columns.map((c) => ({ ...c, model: modelOf(c), text: "", result: undefined, busy: true }));
    setColumns(started);
    await Promise.all(started.map(async (c) => {
      const controller = new AbortController();
      running.current.set(c.id, controller);
      const body = requestBody({
        baseUrl: "", model: c.model, maxTokens, stream, cache: "bypass", temperature: customTemperature ? temperature : undefined,
        messages: [...(system.trim() ? [{ role: "system", content: system }] : []), { role: "user", content: images.length ? [...(prompt.trim() ? [{ type: "text" as const, text: prompt }] : []), ...images.map((i) => ({ type: "image_url" as const, image_url: { url: i.url, detail: i.detail } }))] : prompt }],
      });
      const result = await sendChat(`/api/teams/${team.id}/playground/chat/completions`, body, controller.signal, (text) => update(c.id, { text }));
      running.current.delete(c.id);
      update(c.id, { busy: false, text: result.text, result });
    }));
    await client.invalidateQueries({ queryKey: ["team", team.id] });
  };

  return (
    <>
      <p className="mb-4 max-w-2xl text-sm text-muted-foreground">Send one prompt to up to four models at once. Each is a separate request with its own limits, budget and record. Prompts and answers are not kept here. To compare versions of a prompt on many cases, use an <Link href="/app/prompts?tab=experiments" className="text-primary hover:underline">experiment</Link>.</p>
      <Card className="mb-4 p-4">
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); void run(); }}>
          <div className="grid gap-4 lg:grid-cols-[1fr_2fr]">
            <Field label="Shared system prompt">{(p) => <Textarea {...p} rows={4} value={system} onChange={(e) => setSystem(e.target.value)} />}</Field>
            <ImageInput state={attached} disabled={busy}><Field label="Shared prompt">{(p) => <Textarea {...p} rows={4} value={prompt} onChange={(e) => setPrompt(e.target.value)} />}</Field></ImageInput>
          </div>
          {images.length > 0 && <p className="text-sm" data-testid="image-destinations">{receivers.length ? <>{images.length === 1 ? "The image" : `All ${images.length} images`} will be sent to {receivers.map((r, i) => <span key={i}>{i > 0 && ", "}{r.startsWith("relay/") && "a model of "}<span className="font-mono text-[13px]">{r}</span>{r.startsWith("relay/") && " (more than one if the first fails)"}</span>)}.</> : "None of the chosen models takes images."}</p>}
          <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
            <Field label="Max output tokens" className="w-36">{(p) => <Input {...p} type="number" min={1} max={128_000} className="h-8" value={maxTokens} onChange={(e) => setMaxTokens(Math.max(1, Number(e.target.value) || 1))} />}</Field>
            <div className="flex h-8 items-center gap-2"><Switch id="compare-temp" checked={customTemperature} onCheckedChange={setCustomTemperature} /><Label htmlFor="compare-temp">Temperature</Label>{customTemperature && <><Slider className="w-28" aria-label="Temperature" min={0} max={2} step={0.1} value={[temperature]} onValueChange={([v]) => setTemperature(v ?? 0)} /><span className="w-6 text-sm tabular-nums">{temperature.toFixed(1)}</span></>}</div>
            <div className="flex h-8 items-center gap-2"><Switch id="compare-stream" checked={stream} onCheckedChange={setStream} /><Label htmlFor="compare-stream">Stream</Label></div>
            <div className="flex h-8 items-center gap-2"><Switch id="compare-policies" checked={policiesToo} onCheckedChange={setPoliciesToo} /><Label htmlFor="compare-policies">Offer routing policies</Label></div>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3 border-t pt-4">
            <p className="text-sm text-muted-foreground" data-testid="compare-estimate">{unknown < columns.length ? <>At most about <strong className="font-medium text-foreground tabular-nums">{money(total)}</strong> together, if every answer uses all {count(maxTokens)} tokens.</> : "The cost cannot be estimated in advance."}{unknown > 0 && unknown < columns.length && ` Not counting ${plural(unknown, "column")} without a fixed price.`}</p>
            {busy ? <Button type="button" variant="outline" onClick={() => running.current.forEach((c) => c.abort())}><Square /> Cancel all</Button> : <Button type="submit" disabled={!ready}><Send /> Run {plural(columns.length, "request")}</Button>}
          </div>
        </form>
      </Card>
      {providers.data && refs.length === 0 && <p className="mb-4 text-sm text-muted-foreground">No chat model is enabled. <Link href="/app/providers" className="text-primary hover:underline">Open providers</Link></p>}
      <div className="grid gap-4 md:grid-cols-2 2xl:grid-cols-4">
        {columns.map((c, i) => {
          const name = modelOf(c) || `model ${i + 1}`;
          const noTemperature = customTemperature && models.get(modelOf(c))?.supports_temperature === false;
          return (
            <Card key={c.id} data-testid={`compare-${i + 1}`}>
              <div className="flex items-center gap-1.5 border-b p-2">
                <Select aria-label={`Model ${i + 1}`} className="min-w-0 flex-1" disabled={c.busy} value={modelOf(c)} onChange={(e) => update(c.id, { model: e.target.value, text: "", result: undefined })}>
                  <optgroup label="Models, without fallback">{refs.map((m) => <option key={m}>{m}</option>)}</optgroup>
                  {(aliases.length > 0 || c.model.startsWith("relay/")) && <optgroup label="Policies, another model may answer">{[...new Set([...aliases, ...(c.model.startsWith("relay/") ? [c.model] : [])])].map((a) => <option key={a}>{a}</option>)}</optgroup>}
                </Select>
                {c.busy ? <Button type="button" size="icon-sm" variant="ghost" aria-label={`Cancel ${name}`} onClick={() => running.current.get(c.id)?.abort()}><Square /></Button>
                  : <Button type="button" size="icon-sm" variant="ghost" aria-label={`Take out ${name}`} disabled={columns.length === 1 || busy} onClick={() => setColumns(columns.filter((x) => x.id !== c.id))}><X /></Button>}
              </div>
              {blind(c) && <p className="border-b px-3 py-2 text-xs text-warning">This model does not take images, so Relay will refuse the request without sending them.</p>}
              {noTemperature && <p className="border-b px-3 py-2 text-xs text-warning">This model does not accept a custom temperature, so Relay will refuse the request.</p>}
              <Answer column={c} name={name} />
            </Card>
          );
        })}
        {columns.length < MAX_COLUMNS && <button type="button" disabled={busy || refs.length === 0} onClick={() => setColumns([...columns, { id: Math.max(...columns.map((c) => c.id)) + 1, model: refs[columns.length % refs.length] ?? "", text: "", busy: false }])} className="flex min-h-24 items-center justify-center gap-2 rounded-lg border border-dashed text-sm text-muted-foreground outline-none hover:bg-accent hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"><Plus className="size-4" aria-hidden /> Add a model</button>}
      </div>
    </>
  );
}
