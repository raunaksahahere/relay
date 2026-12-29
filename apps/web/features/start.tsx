"use client";

import { Check } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Badge, Card, CodeBlock, CopyButton, Loaded, PageHeader, Select, SimulatedBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { useConfig, useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago } from "@/lib/format";
import { curl } from "@/lib/snippets";
import { cn } from "@/lib/utils";

type Source = "simulated" | "local" | "hosted";
interface Seen { id: string; created_at: string; requested_model: string; provider: string | null; model: string | null; simulated: boolean; error_code: string | null; error_message: string | null }
export interface Setup {
  sources: Record<Source, { providers: { slug: string; name: string; ready: boolean }[]; models: string[] }>;
  active_keys: number;
  completed_request: Seen | null;
  failed_request: Seen | null;
}

const SOURCES: { id: Source; title: string; text: string }[] = [
  { id: "simulated", title: "Simulated models", text: "Try Relay without an account or any cost. The answers are generated text, not a real model." },
  { id: "local", title: "A model on this machine", text: "Use Ollama or another server that you run." },
  { id: "hosted", title: "Your provider account", text: "Use your own key for OpenAI, Anthropic, Gemini and others. They charge you." },
];

function Step({ n, title, done, children }: { n: number; title: string; done: boolean; children: React.ReactNode }) {
  return (
    <li className="flex gap-3.5">
      <span className={cn("mt-px flex size-6 shrink-0 items-center justify-center rounded-full border text-xs font-medium tabular-nums", done && "border-primary bg-primary text-primary-foreground")}>
        {done ? <Check className="size-3.5" aria-label="Done" /> : n}
      </span>
      <div className="min-w-0 flex-1 space-y-3 pb-8"><h2 className="leading-6 font-medium">{title}</h2>{children}</div>
    </li>
  );
}

function Missing({ source, setup, manage }: { source: Source; setup: Setup; manage: boolean }) {
  const { providers } = setup.sources[source];
  const waiting = providers.filter((p) => !p.ready);
  if (source === "simulated") return <p className="text-sm text-muted-foreground">Simulated providers are off on this server. An operator turns them on with RELAY_MOCK_PROVIDERS_ENABLED, or choose another source.</p>;
  if (!manage) return <p className="text-sm text-muted-foreground">Nothing is connected yet, and your role cannot add providers. Ask an admin or owner of the team.</p>;
  return (
    <div className="space-y-3 text-sm text-muted-foreground">
      <p>{source === "local" ? "No local model is ready. Start the server, pull a model, then connect it and import the model." : "No provider has a key and an enabled model yet. The wizard checks the key before it is saved."}</p>
      <div className="flex flex-wrap gap-2">
        <Button asChild size="sm"><Link href="/app/providers/new">Connect a provider</Link></Button>
        {waiting.slice(0, 4).map((p) => <Button key={p.slug} asChild size="sm" variant="outline"><Link href={`/app/providers/${p.slug}`}>Set up {p.name}</Link></Button>)}
      </div>
    </div>
  );
}

function Guide({ setup }: { setup: Setup }) {
  const { can } = useTeam();
  const config = useConfig();
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  // In the address, so a reload or a visit to another page does not lose it.
  const asked = SOURCES.find((s) => s.id === params.get("with"))?.id;
  const source: Source = asked ?? (setup.sources.hosted.models.length ? "hosted" : setup.sources.local.models.length ? "local" : "simulated");
  const models = setup.sources[source].models;
  const model = models.find((m) => m === params.get("model")) ?? models[0];
  const set = (next: Record<string, string>) => router.replace(`${pathname}?${new URLSearchParams(next)}`, { scroll: false });
  const [key, setKey] = useState<{ value: string; model: string } | null>(null);
  const create = useTeamMutation<void, { key: string }>({
    path: "/keys", refresh: ["/keys", "/setup"],
    body: () => ({ name: "First application", scopes: ["chat", "models"], allowed_models: [model], expires_in_days: 30 }),
  });
  const { completed_request: done, failed_request: failed } = setup;
  return (
    <ol className="max-w-3xl">
      <Step n={1} title="Choose what answers" done={models.length > 0}>
        <div role="radiogroup" aria-label="What answers" className="grid gap-3 sm:grid-cols-3">
          {SOURCES.map((s) => (
            <button key={s.id} type="button" role="radio" aria-checked={source === s.id} onClick={() => set({ with: s.id })}
              className="flex flex-col items-start gap-1 rounded-lg border bg-card p-3 text-left outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring aria-checked:border-primary">
              <span className="text-sm font-medium">{s.title}</span>
              <span className="text-xs text-muted-foreground">{s.text}</span>
              <Badge tone={setup.sources[s.id].models.length ? "good" : "neutral"} className="mt-1">{setup.sources[s.id].models.length ? "Ready" : "Not connected"}</Badge>
            </button>
          ))}
        </div>
        {models.length === 0 && <Missing source={source} setup={setup} manage={can("manage_config")} />}
      </Step>
      <Step n={2} title="Choose a model" done={!!model}>
        {model ? (
          <Select aria-label="Model" className="w-full max-w-md" value={model} onChange={(e) => set({ with: source, model: e.target.value })}>{models.map((m) => <option key={m}>{m}</option>)}</Select>
        ) : <p className="text-sm text-muted-foreground">Appears when a source is connected.</p>}
      </Step>
      <Step n={3} title="Create a key for your application" done={!!key || setup.active_keys > 0}>
        {key ? (
          <>
            <p className="text-sm text-muted-foreground">Copy it now: Relay stores only a hash. It can call {key.model} and expires in 30 days.</p>
            <div className="flex items-center gap-1 rounded-md border bg-card py-1.5 pr-1.5 pl-3">
              <code className="min-w-0 flex-1 font-mono text-xs break-all" data-testid="new-key">{key.value}</code>
              <CopyButton text={key.value} label="Copy API key" />
            </div>
          </>
        ) : can("manage_keys") ? (
          <>
            {setup.active_keys > 0 && <p className="text-sm text-muted-foreground">The team has {setup.active_keys} active {setup.active_keys === 1 ? "key" : "keys"}. Use one that you saved, or create another.</p>}
            <Button size="sm" variant={setup.active_keys ? "outline" : "default"} disabled={!model || create.isPending}
              onClick={() => create.mutate(undefined, { onSuccess: (r) => setKey({ value: r.key, model: model! }) })}>Create key</Button>
          </>
        ) : <p className="text-sm text-muted-foreground">Your role cannot create keys. Ask a developer, admin or owner of the team for one.</p>}
      </Step>
      <Step n={4} title="Send a request" done={!!done}>
        {config.data && model && (
          <CodeBlock title="Terminal" code={`export RELAY_API_KEY="paste the key here"\n${curl({ baseUrl: config.data.public_api_url, model, messages: [{ role: "user", content: "Say hello" }], maxTokens: 64 })}`} />
        )}
        <p className="text-sm text-muted-foreground">On this machine, <code className="font-mono text-xs">./relay login</code> and <code className="font-mono text-xs">./relay test</code> do the same without copying a key.</p>
        <div role="status" className="text-sm">
          {done ? (
            <div className="flex flex-wrap items-center gap-2">
              <span>Relay completed a request to <span className="font-mono text-xs">{done.provider ? `${done.provider}/${done.model}` : done.requested_model}</span> {ago(done.created_at)}.</span>
              {done.simulated && <SimulatedBadge />}
              <Link href={`/app/requests?id=${done.id}`} className="text-primary hover:underline">Inspect routing, cost and trace</Link>
            </div>
          ) : !failed && <span className="text-muted-foreground">Waiting for a request with one of the team&apos;s keys…</span>}
          {failed && (
            <p className="text-destructive">The last request failed: {failed.error_message ?? failed.error_code}. <Link href={`/app/requests?id=${failed.id}`} className="underline">Inspect it</Link></p>
          )}
        </div>
      </Step>
    </ol>
  );
}

export function StartPage() {
  const setup = useTeamQuery<Setup>("/setup", { refetchInterval: 2_500 });
  return (
    <>
      <PageHeader title="Get started" description="From nothing to a request that you can inspect. You can leave and come back." />
      <Card className="p-5"><Loaded query={setup}>{(data) => <Guide setup={data} />}</Loaded></Card>
    </>
  );
}
