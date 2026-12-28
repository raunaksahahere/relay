"use client";

import { useQueryClient } from "@tanstack/react-query";
import { json } from "@codemirror/lang-json";
import CodeMirror from "@uiw/react-codemirror";
import { MessageSquare, RotateCcw, Send, Square } from "lucide-react";
import Link from "next/link";
import { useTheme } from "next-themes";
import { useEffect, useRef, useState } from "react";

import { ImageInput, useImages } from "@/components/image-input";
import { Badge, Card, CardHeader, CodeBlock, CopyButton, Definition, EmptyState, Field, PageHeader, Select, SimulatedBadge, ToolCalls } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { Compare, upperBound } from "@/features/compare";
import { useConfig, useTeam, useTeamQuery } from "@/hooks/use-session";
import { api } from "@/lib/api";
import { count, duration, label, money } from "@/lib/format";
import { type Attachment, imageTokens } from "@/lib/images";
import { curl, javascriptSnippet, pythonSnippet, requestBody, type SnippetInput } from "@/lib/snippets";
import { type ChatResult, type RelayMeta, sendChat, sendResponse } from "@/lib/stream";
import { cn } from "@/lib/utils";
import type { ContentPart, Effort, Model, Policy, Provider, RequestDetail, ToolCall } from "@/types/api";

interface Turn {
  role: "user" | "assistant" | "tool"; content: string;
  tool_calls?: ToolCall[]; tool_call_id?: string; error?: string; cancelled?: boolean;
  images?: Attachment[];
  /** The answer's items, which the Responses endpoint wants back as they came. */
  items?: unknown[];
}

const EFFORTS: Effort[] = ["none", "low", "medium", "high", "xhigh", "max"];

function chatContent(t: Turn): string | null | ContentPart[] {
  if (t.images?.length) return [...(t.content ? [{ type: "text" as const, text: t.content }] : []), ...t.images.map((i) => ({ type: "image_url" as const, image_url: { url: i.url, detail: i.detail } }))];
  return t.tool_calls && !t.content ? null : t.content;
}

/** The conversation as the Responses endpoint takes it. Nothing is stored, so all of it is sent. */
export function responseInput(turns: Turn[]): unknown[] {
  return turns.flatMap((t): unknown[] => {
    if (t.role === "tool") return [{ type: "function_call_output", call_id: t.tool_call_id, output: t.content }];
    if (t.role === "assistant") return t.items ?? (t.content ? [{ role: "assistant", content: t.content }] : []);
    if (!t.images?.length) return [{ role: "user", content: t.content }];
    return [{ role: "user", content: [...(t.content ? [{ type: "input_text", text: t.content }] : []), ...t.images.map((i) => ({ type: "input_image", image_url: i.url, detail: i.detail }))] }];
  });
}

/** Responses have no Relay object in the body, so the figures come from the request's record. */
const metaOf = (r: RequestDetail): RelayMeta => ({
  request_id: r.id, provider: r.provider, model: r.model, strategy: r.strategy, attempts: r.attempt_count, fallback_count: r.fallback_count,
  cache: r.cache_status, cost_usd: String(r.cost_micro / 1e6), cost_status: r.cost_status, latency_ms: r.latency_ms ?? 0, ttft_ms: r.ttft_ms, trace_id: r.trace_id, simulated: r.simulated,
});

const EXAMPLE_TOOLS = JSON.stringify([{ type: "function", function: { name: "get_weather", description: "Current weather for a city", parameters: { type: "object", properties: { city: { type: "string" } }, required: ["city"] } } }], null, 2);
const EXAMPLE_SCHEMA = JSON.stringify({ type: "object", properties: { city: { type: "string" }, celsius: { type: "number" } }, required: ["city", "celsius"], additionalProperties: false }, null, 2);

/** The text of an optional JSON setting, or why it cannot be sent. */
export function parseSetting(text: string, kind: "tools" | "schema"): { value?: unknown; error?: string } {
  if (!text.trim()) return kind === "tools" ? {} : { error: "Enter a JSON schema" };
  try {
    const value: unknown = JSON.parse(text);
    if (kind === "tools") return Array.isArray(value) ? { value } : { error: "Tools must be a JSON array" };
    return value && typeof value === "object" && !Array.isArray(value) ? { value } : { error: "The schema must be a JSON object" };
  } catch {
    return { error: "Not valid JSON" };
  }
}

export function PlaygroundPage() {
  const [mode, setMode] = useState("chat");
  return (
    <Tabs value={mode} onValueChange={setMode} className="gap-0">
      <PageHeader title="Playground" description="Requests here go through the same pipeline as the API and count against your limits and budgets." />
      <TabsList className="mb-4" aria-label="Playground mode"><TabsTrigger value="chat">Chat</TabsTrigger><TabsTrigger value="compare">Compare</TabsTrigger></TabsList>
      {/* The conversation stays when looking at a comparison, and the other way round. */}
      <TabsContent value="chat" forceMount className="data-[state=inactive]:hidden"><Chat /></TabsContent>
      <TabsContent value="compare" forceMount className="data-[state=inactive]:hidden"><Compare /></TabsContent>
    </Tabs>
  );
}

function Chat() {
  const { team } = useTeam();
  const client = useQueryClient();
  const config = useConfig();
  const { resolvedTheme } = useTheme();
  const providers = useTeamQuery<Provider[]>("/providers");
  const policies = useTeamQuery<Policy[]>("/routing/policies");
  const [endpoint, setEndpoint] = useState<"chat" | "responses">("chat");
  const [effort, setEffort] = useState("");
  const attached = useImages();
  const [model, setModel] = useState("relay/auto");
  const [strategy, setStrategy] = useState("");
  const [system, setSystem] = useState("");
  const [customTemperature, setCustomTemperature] = useState(false);
  const [temperature, setTemperature] = useState(0.7);
  const [maxTokens, setMaxTokens] = useState(512);
  const [stream, setStream] = useState(true);
  const [cache, setCache] = useState(false);
  const [toolsText, setToolsText] = useState("");
  const [toolChoice, setToolChoice] = useState("");
  const [format, setFormat] = useState("");
  const [schemaText, setSchemaText] = useState(EXAMPLE_SCHEMA);
  const [results, setResults] = useState<Record<string, string>>({});
  const [draft, setDraft] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [result, setResult] = useState<ChatResult | null>(null);
  // One conversation is one session. Only its name reaches the request log.
  const session = useRef("");
  const abort = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => { if (turns.length) end.current?.scrollIntoView({ block: "nearest" }); }, [turns]);
  useEffect(() => () => abort.current?.abort(), []);

  const usable = providers.data?.filter((p) => p.enabled).flatMap((p) => p.models.filter((m) => m.enabled && m.kind === "chat").map((m) => ({ ref: `${p.slug}/${m.upstream_id}`, m }))) ?? [];
  const models = usable.map((u) => u.ref);
  const isAlias = model.startsWith("relay/");
  const rules = policies.data?.find((p) => p.alias === model)?.rules.map((r) => r.model_id) ?? [];
  // Every model that may answer. What none of them can do is not offered.
  const targets: Model[] = usable.filter((u) => (isAlias ? rules.includes(u.m.id) : u.ref === model)).map((u) => u.m);
  const responses = endpoint === "responses";
  const known = targets.length > 0;
  const seeing = targets.filter((m) => m.supports_vision);
  const noImages = known && seeing.length === 0 ? (isAlias ? "No model of this policy takes images" : "This model does not take images") : undefined;
  const efforts = EFFORTS.filter((e) => targets.some((m) => m.supports_responses && m.reasoning_efforts.includes(e)));
  const noEffort = !responses ? "Only on the Responses endpoint." : known && !efforts.length ? (isAlias ? "No model of this policy has this setting." : "This model has no such setting.") : undefined;
  const sentEffort = responses && !noEffort ? effort : "";
  const tools = parseSetting(toolsText, "tools");
  const schema = format === "json_schema" ? parseSetting(schemaText, "schema") : {};
  const invalid = Boolean(tools.error || schema.error);
  const last = turns.at(-1);
  // A conversation cannot continue until every tool call has a result.
  const pending = !busy && last?.role === "assistant" ? (last.tool_calls ?? []) : [];
  const buildInput = (history: Turn[]): SnippetInput => ({
    baseUrl: config.data?.public_api_url ?? "http://localhost:8000",
    model,
    messages: [...(system.trim() ? [{ role: "system", content: system }] : []), ...history.filter((t) => t.content || t.tool_calls || t.images?.length || t.role === "tool").map((t) => ({ role: t.role, content: chatContent(t), tool_calls: t.tool_calls, tool_call_id: t.tool_call_id }))],
    ...(responses ? { endpoint, input: responseInput(history), instructions: system.trim() || undefined, effort: sentEffort || undefined } : {}),
    tools: tools.value as unknown[] | undefined,
    toolChoice: toolChoice || undefined,
    responseFormat: format === "json_object" ? { type: "json_object" } : format === "json_schema" && schema.value ? { type: "json_schema", json_schema: { name: "answer", schema: schema.value, strict: true } } : undefined,
    temperature: customTemperature ? temperature : undefined,
    maxTokens,
    stream,
    strategy: isAlias ? strategy : undefined,
    cache: cache ? "use" : "bypass",
  });
  const draftTurn: Turn = { role: "user", content: draft.trim() || (attached.images.length ? "" : "Hello"), ...(attached.images.length ? { images: attached.images } : {}) };
  const snippet = buildInput(turns.at(-1)?.role === "assistant" ? turns.slice(0, -1) : turns.length ? turns : [draftTurn]);
  const nothing = !draft.trim() && !attached.images.length;
  const sentImages = [...turns.flatMap((t) => t.images ?? []), ...attached.images];
  const text = system + turns.map((t) => t.content).join("") + draft + toolsText;
  const bounds = (sentImages.length ? seeing : targets).map((m) => upperBound(m, text.length, maxTokens, sentImages.reduce((sum, i) => sum + imageTokens(m.image_rule, i), 0)));
  const bound = bounds.length && bounds.every((b) => b != null) ? Math.max(...(bounds as number[])) : null;

  const send = async () => {
    const content = draft.trim();
    if (nothing || busy || invalid || pending.length || (attached.images.length && noImages)) return;
    setDraft("");
    const images = attached.images;
    attached.clear();
    await run([...turns, { role: "user", content, ...(images.length ? { images } : {}) }]);
  };

  const sendResults = async () => {
    if (busy || invalid) return;
    const answers: Turn[] = pending.map((c) => ({ role: "tool", tool_call_id: c.id, content: results[c.id] ?? "" }));
    setResults({});
    // Forcing a call again would never let the model answer.
    await run([...turns, ...answers], toolChoice === "required" ? "auto" : toolChoice);
  };

  const run = async (history: Turn[], choice = toolChoice) => {
    setTurns([...history, { role: "assistant", content: "" }]);
    setResult(null);
    setBusy(true);
    const controller = new AbortController();
    abort.current = controller;
    const update = (change: Partial<Turn>) => setTurns((old) => [...old.slice(0, -1), { ...old.at(-1)!, ...change }]);
    if (history.length === 1 || !session.current) session.current = `playground-${crypto.getRandomValues(new Uint32Array(2)).join("")}`;
    const post = responses ? sendResponse : sendChat;
    const outcome = await post(`/api/teams/${team.id}/playground/${responses ? "responses" : "chat/completions"}`, requestBody({ ...buildInput(history), toolChoice: choice || undefined }), controller.signal, (text) => update({ content: text }), session.current);
    const complete = !outcome.error && !outcome.cancelled;
    update({ content: outcome.text, tool_calls: complete ? outcome.toolCalls : undefined, items: complete ? outcome.output : undefined, error: outcome.error?.message, cancelled: outcome.cancelled });
    setResult(outcome);
    setBusy(false);
    abort.current = null;
    if (responses && outcome.requestId && !outcome.cancelled) {
      const record = await api<RequestDetail>(`/teams/${team.id}/requests/${outcome.requestId}`).catch(() => null);
      if (record) setResult((now) => (now === outcome ? { ...outcome, meta: metaOf(record) } : now));
    }
    await client.invalidateQueries({ queryKey: ["team", team.id] });
  };

  const meta = result?.meta;
  return (
    <>
      {/* On a wide screen it shares the row of the tabs. */}
      <div className="mb-4 flex justify-end sm:-mt-12">
        <Button variant="outline" size="sm" disabled={busy || turns.length === 0} onClick={() => { setTurns([]); setResult(null); setResults({}); attached.clear(); }}><RotateCcw /> New conversation</Button>
      </div>
      <div className="grid gap-4 lg:grid-cols-[17rem_minmax(0,1fr)] xl:grid-cols-[17rem_minmax(0,1fr)_22rem]">
        <Card className="space-y-5 self-start p-4">
          <Field label="Endpoint" hint={turns.length ? "Start a new conversation to change it." : responses ? "Items and named events. Relay stores no responses." : "Messages and choices."}>
            {(p) => <Select {...p} className="w-full" disabled={turns.length > 0} value={endpoint} onChange={(e) => setEndpoint(e.target.value as typeof endpoint)}><option value="chat">Chat Completions</option><option value="responses">Responses</option></Select>}
          </Field>
          <Field label="Model" hint={isAlias ? "Relay picks a model by the policy." : "Goes to this model only, without fallback."}>
            {(p) => (
              <Select {...p} className="w-full" value={model} onChange={(e) => setModel(e.target.value)}>
                <optgroup label="Routing policies">{(policies.data ?? []).filter((x) => x.enabled).map((x) => <option key={x.id}>{x.alias}</option>)}</optgroup>
                <optgroup label="Models">{models.map((m) => <option key={m}>{m}</option>)}</optgroup>
              </Select>
            )}
          </Field>
          <Field label="Strategy" hint={isAlias ? undefined : "Only applies to routing policies."}>
            {(p) => (
              <Select {...p} className="w-full" disabled={!isAlias} value={strategy} onChange={(e) => setStrategy(e.target.value)}>
                <option value="">As set in the policy</option>
                {["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"].map((s) => <option key={s} value={s}>{label(s)}</option>)}
              </Select>
            )}
          </Field>
          <Field label="System prompt">{(p) => <Textarea {...p} rows={3} value={system} onChange={(e) => setSystem(e.target.value)} />}</Field>
          <div className="space-y-2.5">
            <div className="flex items-center justify-between"><Label htmlFor="temp-on">Temperature</Label><Switch id="temp-on" checked={customTemperature} onCheckedChange={setCustomTemperature} /></div>
            {customTemperature ? (
              <div className="flex items-center gap-3"><Slider aria-label="Temperature" min={0} max={2} step={0.1} value={[temperature]} onValueChange={([v]) => setTemperature(v ?? 0)} /><span className="w-6 text-right text-sm tabular-nums">{temperature.toFixed(1)}</span></div>
            ) : <p className="text-xs text-muted-foreground">Model default</p>}
          </div>
          <Field label="Reasoning effort" hint={noEffort}>
            {(p) => <Select {...p} className="w-full" disabled={Boolean(noEffort)} value={sentEffort} onChange={(e) => setEffort(e.target.value)}><option value="">Model default</option>{efforts.map((e) => <option key={e} value={e}>{label(e)}</option>)}</Select>}
          </Field>
          <Field label="Max output tokens" hint={responses && maxTokens < 16 ? "This endpoint needs at least 16." : undefined}>{(p) => <Input {...p} type="number" min={1} max={128000} value={maxTokens} onChange={(e) => setMaxTokens(Math.max(1, Number(e.target.value) || 1))} />}</Field>
          <div className="flex items-center justify-between"><Label htmlFor="stream">Stream the answer</Label><Switch id="stream" checked={stream} onCheckedChange={setStream} /></div>
          <div><div className="flex items-center justify-between"><Label htmlFor="cache">Use the cache</Label><Switch id="cache" checked={cache && !responses} disabled={responses} onCheckedChange={setCache} /></div>{(responses || sentImages.length > 0) && <p className="mt-1 text-xs text-muted-foreground">{responses ? "Responses are never cached." : "Requests with images are never cached."}</p>}</div>
          <details className="border-t pt-4">
            <summary className="cursor-pointer text-sm font-medium">Tools and output format</summary>
            <div className="mt-4 space-y-4">
              <Field label="Tools (JSON)" error={tools.error} hint={"Function definitions. Relay returns the calls; it does not run them."}>{(p) => <Textarea {...p} rows={5} spellCheck={false} className="font-mono text-xs" value={toolsText} onChange={(e) => setToolsText(e.target.value)} />}</Field>
              {!toolsText.trim() && <Button type="button" size="xs" variant="outline" onClick={() => setToolsText(EXAMPLE_TOOLS)}>Use an example tool</Button>}
              <Field label="Tool choice">{(p) => <Select {...p} className="w-full" disabled={!toolsText.trim()} value={toolChoice} onChange={(e) => setToolChoice(e.target.value)}><option value="">Model decides</option><option value="required">Must call a tool</option><option value="none">No calls</option></Select>}</Field>
              <Field label="Response format">{(p) => <Select {...p} className="w-full" value={format} onChange={(e) => setFormat(e.target.value)}><option value="">Text</option><option value="json_object">JSON object</option><option value="json_schema">JSON schema</option></Select>}</Field>
              {format === "json_schema" && <Field label="Schema" error={schema.error}>{(p) => <Textarea {...p} rows={6} spellCheck={false} className="font-mono text-xs" value={schemaText} onChange={(e) => setSchemaText(e.target.value)} />}</Field>}
              <p className="text-xs text-muted-foreground">Relay only uses models that support what you ask for.</p>
            </div>
          </details>
        </Card>

        <Card className="flex h-[36rem] min-w-0 flex-col">
          <div className="flex-1 space-y-4 overflow-y-auto p-4" aria-live="polite" aria-busy={busy}>
            {turns.length === 0 ? <EmptyState icon={MessageSquare} title="Send a message to start">Try the same prompt with different strategies and compare cost and latency.</EmptyState> : turns.map((t, i) => (
              <div key={i} className={cn("max-w-[85%] text-sm leading-relaxed", t.role !== "assistant" ? "ml-auto w-fit rounded-lg bg-accent px-3.5 py-2.5" : "")}>
                <p className={t.role === "tool" ? "text-xs text-muted-foreground" : "sr-only"}>{t.role === "user" ? "You" : t.role === "tool" ? "Tool result" : "Answer"}</p>
                {t.images && <ul className="mb-2 flex flex-wrap gap-2">{t.images.map((image) => (
                  // eslint-disable-next-line @next/next/no-img-element -- a data URL needs no optimizer
                  <li key={image.id}><img src={image.url} alt={image.name} className="max-h-32 rounded-md border" /></li>
                ))}</ul>}
                <p className="break-words whitespace-pre-wrap" data-testid={t.role === "assistant" ? "answer" : undefined}>{t.content}{busy && i === turns.length - 1 && <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-primary align-text-bottom" aria-hidden />}</p>
                {t.tool_calls && <ToolCalls calls={t.tool_calls} />}
                {t.error && <p role="alert" className="mt-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-destructive">{t.error}</p>}
                {t.cancelled && <p className="mt-1 text-xs text-muted-foreground">Cancelled</p>}
              </div>
            ))}
            {pending.length > 0 && (
              <form className="space-y-2 rounded-md border border-dashed p-3" onSubmit={(e) => { e.preventDefault(); void sendResults(); }}>
                <p className="text-xs text-muted-foreground">The model asked for these calls. Enter what your application would return.</p>
                {pending.map((c) => <Input key={c.id} required aria-label={`Result of ${c.function.name}`} placeholder={`Result of ${c.function.name}`} value={results[c.id] ?? ""} onChange={(e) => setResults((old) => ({ ...old, [c.id]: e.target.value }))} />)}
                <Button type="submit" size="sm" disabled={invalid}>Send results</Button>
              </form>
            )}
            <div ref={end} />
          </div>
          <form className="border-t p-3" onSubmit={(e) => { e.preventDefault(); void send(); }}>
            <ImageInput state={attached} disabled={busy} reason={noImages} details={!known || seeing.some((m) => m.image_rule?.details?.length)}>
            <div className="flex items-end gap-2">
            <Textarea aria-label="Message" placeholder="Message" rows={2} className="max-h-40 min-h-0 resize-none" value={draft} onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void send(); } }} />
            {busy ? <Button type="button" variant="outline" onClick={() => abort.current?.abort()}><Square /> Cancel</Button> : <Button type="submit" disabled={nothing || invalid || pending.length > 0 || Boolean(attached.images.length && noImages)}><Send /> Send</Button>}
            </div>
            </ImageInput>
            {bound != null && <p className="mt-1.5 text-xs text-muted-foreground" data-testid="estimate">At most about {money(bound)}{isAlias && " on the dearest model of this policy"}{sentImages.length > 0 && `, with ${sentImages.length === 1 ? "one image" : `${sentImages.length} images`} counted at the highest price they may have`}.</p>}
          </form>
        </Card>

        <div className="min-w-0 space-y-4 lg:col-span-2 xl:col-span-1">
          <Card>
            <CardHeader title="Last response" actions={meta?.simulated ? <SimulatedBadge /> : undefined} />
            {meta ? (
              <div className="px-4 pb-4" data-testid="response-meta">
                <Definition items={[
                  ["Provider", meta.provider ?? "–"],
                  ["Model", meta.model ?? "–"],
                  ...(result?.upstreamApi ? [["Provider's API", (result.upstreamApi === "responses") === responses ? "Responses, not translated" : <Badge key="t" tone="info">Translated to {result.upstreamApi === "responses" ? "Responses" : "its own format"}</Badge>] as [string, React.ReactNode]] : []),
                  ["Cost", `$${meta.cost_usd}`],
                  ["Tokens", result?.usage ? `${count(result.usage.prompt_tokens)} in, ${count(result.usage.completion_tokens)} out` : "–"],
                  ...(result?.usage?.reasoning_tokens ? [["Reasoning", `${count(result.usage.reasoning_tokens)} of the output tokens`] as [string, React.ReactNode]] : []),
                  ["Latency", duration(meta.latency_ms)],
                  ["First token", duration(meta.ttft_ms)],
                  ["Attempts", meta.fallback_count > 0 ? <span key="a">{meta.attempts} <Badge tone="info">Fallback used</Badge></span> : meta.attempts],
                  ["Cache", label(meta.cache)],
                ]} />
                <Link href={`/app/requests?id=${meta.request_id}`} className="mt-4 inline-block text-sm text-primary hover:underline">Inspect routing and trace</Link>
              </div>
            ) : (
              <p className="px-4 pb-5 text-sm text-muted-foreground">
                {result?.requestId ? <Link href={`/app/requests?id=${result.requestId}`} className="text-primary hover:underline">Inspect this request</Link> : "Provider, cost and timing appear here."}
              </p>
            )}
          </Card>
          <Tabs defaultValue="curl">
            <TabsList className="w-full"><TabsTrigger value="curl">cURL</TabsTrigger><TabsTrigger value="python">Python</TabsTrigger><TabsTrigger value="js">JavaScript</TabsTrigger><TabsTrigger value="raw">Raw</TabsTrigger></TabsList>
            <TabsContent value="curl"><CodeBlock title="Terminal" code={curl(snippet)} /></TabsContent>
            <TabsContent value="python"><CodeBlock title="OpenAI SDK for Python" code={pythonSnippet(snippet)} /></TabsContent>
            <TabsContent value="js"><CodeBlock title="OpenAI SDK for JavaScript" code={javascriptSnippet(snippet)} /></TabsContent>
            <TabsContent value="raw">
              {result?.raw ? (
                <div className="overflow-hidden rounded-lg border">
                  <div className="flex h-9 items-center justify-between border-b bg-card px-3 text-xs text-muted-foreground">{Array.isArray(result.raw) ? `${result.raw.length} stream events` : "Response body"}<CopyButton text={JSON.stringify(result.raw, null, 2)} label="Copy raw response" /></div>
                  <CodeMirror value={JSON.stringify(result.raw, null, 2)} extensions={[json()]} theme={resolvedTheme === "light" ? "light" : "dark"} editable={false} maxHeight="24rem" basicSetup={{ foldGutter: true, highlightActiveLine: false }} aria-label="Raw response" />
                </div>
              ) : <p className="rounded-lg border bg-card p-4 text-sm text-muted-foreground">Send a message to see the raw response.</p>}
            </TabsContent>
          </Tabs>
        </div>
      </div>
    </>
  );
}
