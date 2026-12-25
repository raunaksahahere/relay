"use client";

import { useQueryClient } from "@tanstack/react-query";
import { json } from "@codemirror/lang-json";
import CodeMirror from "@uiw/react-codemirror";
import { MessageSquare, RotateCcw, Send, Square } from "lucide-react";
import Link from "next/link";
import { useTheme } from "next-themes";
import { useEffect, useRef, useState } from "react";

import { Badge, Card, CardHeader, CodeBlock, CopyButton, Definition, EmptyState, Field, PageHeader, Select, SimulatedBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { useConfig, useTeam, useTeamQuery } from "@/hooks/use-session";
import { count, duration, label } from "@/lib/format";
import { curl, javascriptSnippet, pythonSnippet, requestBody, type SnippetInput } from "@/lib/snippets";
import { type ChatResult, sendChat } from "@/lib/stream";
import { cn } from "@/lib/utils";
import type { Policy, Provider } from "@/types/api";

interface Turn { role: "user" | "assistant"; content: string; error?: string; cancelled?: boolean }

export function PlaygroundPage() {
  const { team } = useTeam();
  const client = useQueryClient();
  const config = useConfig();
  const { resolvedTheme } = useTheme();
  const providers = useTeamQuery<Provider[]>("/providers");
  const policies = useTeamQuery<Policy[]>("/routing/policies");
  const [model, setModel] = useState("relay/auto");
  const [strategy, setStrategy] = useState("");
  const [system, setSystem] = useState("");
  const [customTemperature, setCustomTemperature] = useState(false);
  const [temperature, setTemperature] = useState(0.7);
  const [maxTokens, setMaxTokens] = useState(512);
  const [stream, setStream] = useState(true);
  const [cache, setCache] = useState(false);
  const [draft, setDraft] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [result, setResult] = useState<ChatResult | null>(null);
  const abort = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => { end.current?.scrollIntoView({ block: "nearest" }); }, [turns]);
  useEffect(() => () => abort.current?.abort(), []);

  const models = providers.data?.filter((p) => p.enabled).flatMap((p) => p.models.filter((m) => m.enabled).map((m) => `${p.slug}/${m.upstream_id}`)) ?? [];
  const isAlias = model.startsWith("relay/");
  const buildInput = (history: Turn[]): SnippetInput => ({
    baseUrl: config.data?.public_api_url ?? "http://localhost:8000",
    model,
    messages: [...(system.trim() ? [{ role: "system", content: system }] : []), ...history.filter((t) => t.content).map(({ role, content }) => ({ role, content }))],
    temperature: customTemperature ? temperature : undefined,
    maxTokens,
    stream,
    strategy: isAlias ? strategy : undefined,
    cache: cache ? "use" : "bypass",
  });
  const snippet = buildInput(turns.at(-1)?.role === "assistant" ? turns.slice(0, -1) : turns.length ? turns : [{ role: "user", content: draft || "Hello" }]);

  const send = async () => {
    const content = draft.trim();
    if (!content || busy) return;
    const history: Turn[] = [...turns, { role: "user", content }];
    setDraft("");
    setTurns([...history, { role: "assistant", content: "" }]);
    setResult(null);
    setBusy(true);
    const controller = new AbortController();
    abort.current = controller;
    const update = (change: Partial<Turn>) => setTurns((old) => [...old.slice(0, -1), { ...old.at(-1)!, ...change }]);
    const outcome = await sendChat(`/api/teams/${team.id}/playground/chat/completions`, requestBody(buildInput(history)), controller.signal, (text) => update({ content: text }));
    update({ content: outcome.text, error: outcome.error?.message, cancelled: outcome.cancelled });
    setResult(outcome);
    setBusy(false);
    abort.current = null;
    await client.invalidateQueries({ queryKey: ["team", team.id] });
  };

  const meta = result?.meta;
  return (
    <>
      <PageHeader title="Playground" description="Requests here go through the same pipeline as the API and count against your limits and budgets." actions={
        <Button variant="outline" size="sm" disabled={busy || turns.length === 0} onClick={() => { setTurns([]); setResult(null); }}><RotateCcw /> New conversation</Button>
      } />
      <div className="grid gap-4 lg:grid-cols-[17rem_minmax(0,1fr)] xl:grid-cols-[17rem_minmax(0,1fr)_22rem]">
        <Card className="space-y-5 self-start p-4">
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
          <Field label="Max output tokens">{(p) => <Input {...p} type="number" min={1} max={128000} value={maxTokens} onChange={(e) => setMaxTokens(Math.max(1, Number(e.target.value) || 1))} />}</Field>
          <div className="flex items-center justify-between"><Label htmlFor="stream">Stream the answer</Label><Switch id="stream" checked={stream} onCheckedChange={setStream} /></div>
          <div className="flex items-center justify-between"><Label htmlFor="cache">Use the cache</Label><Switch id="cache" checked={cache} onCheckedChange={setCache} /></div>
        </Card>

        <Card className="flex h-[36rem] min-w-0 flex-col">
          <div className="flex-1 space-y-4 overflow-y-auto p-4" aria-live="polite" aria-busy={busy}>
            {turns.length === 0 ? <EmptyState icon={MessageSquare} title="Send a message to start">Try the same prompt with different strategies and compare cost and latency.</EmptyState> : turns.map((t, i) => (
              <div key={i} className={cn("max-w-[85%] text-sm leading-relaxed", t.role === "user" ? "ml-auto w-fit rounded-lg bg-accent px-3.5 py-2.5" : "")}>
                <p className="sr-only">{t.role === "user" ? "You" : "Answer"}</p>
                <p className="break-words whitespace-pre-wrap" data-testid={t.role === "assistant" ? "answer" : undefined}>{t.content}{busy && i === turns.length - 1 && <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-primary align-text-bottom" aria-hidden />}</p>
                {t.error && <p role="alert" className="mt-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-destructive">{t.error}</p>}
                {t.cancelled && <p className="mt-1 text-xs text-muted-foreground">Cancelled</p>}
              </div>
            ))}
            <div ref={end} />
          </div>
          <form className="flex items-end gap-2 border-t p-3" onSubmit={(e) => { e.preventDefault(); void send(); }}>
            <Textarea aria-label="Message" placeholder="Message" rows={2} className="max-h-40 min-h-0 resize-none" value={draft} onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void send(); } }} />
            {busy ? <Button type="button" variant="outline" onClick={() => abort.current?.abort()}><Square /> Cancel</Button> : <Button type="submit" disabled={!draft.trim()}><Send /> Send</Button>}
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
                  ["Cost", `$${meta.cost_usd}`],
                  ["Tokens", result?.usage ? `${count(result.usage.prompt_tokens)} in, ${count(result.usage.completion_tokens)} out` : "–"],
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
