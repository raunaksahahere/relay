"use client";

import Image from "next/image";
import Link from "next/link";
import { useEffect, useState } from "react";

import { CodeBlock, StatusBadge } from "@/components/common";
import { Logo } from "@/components/logo";
import { SiteHeader } from "@/components/site-header";
import { TopologyView } from "@/components/topology";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { DemoButton } from "@/features/auth";
import { useReplay } from "@/hooks/use-replay";
import { useConfig } from "@/hooks/use-session";
import { duration } from "@/lib/format";
import recording from "@/lib/recorded-traces.json";
import { curl, javascriptSnippet, pythonSnippet } from "@/lib/snippets";
import { foldSteps } from "@/lib/topology";
import { cn } from "@/lib/utils";
import type { TimelineStep } from "@/types/api";

const TRACES = recording.traces as { id: string; title: string; status: string; latency_ms: number; attempts: number; provider: string; steps: TimelineStep[] }[];
const PROVIDERS = [
  { slug: "openai-sim", name: "OpenAI (simulated)", breaker: "closed" as const },
  { slug: "anthropic-sim", name: "Anthropic (simulated)", breaker: "closed" as const },
  { slug: "ollama-sim", name: "Ollama (simulated)", breaker: "closed" as const },
];

function RoutingDemo() {
  const [chosen, setChosen] = useState(TRACES[0]!);
  const { play, visible, playing } = useReplay();
  useEffect(() => { play(TRACES[0]!.steps); }, [play]);
  const topology = foldSteps(visible ?? []);
  return (
    <figure className="rounded-lg border bg-card">
      <div className="flex flex-wrap items-center gap-1.5 border-b p-2.5" role="group" aria-label="Choose what goes wrong">
        <span className="px-2 text-sm text-muted-foreground">What goes wrong?</span>
        {TRACES.map((t) => (
          <button key={t.id} type="button" aria-pressed={t.id === chosen.id} onClick={() => { setChosen(t); play(t.steps); }}
            className={cn("h-8 rounded-md px-3 text-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", t.id === chosen.id && "bg-accent text-foreground")}>{t.title}</button>
        ))}
      </div>
      <div className="overflow-x-auto p-4 sm:p-6" tabIndex={0} role="region" aria-label="How a request is routed"><TopologyView topology={topology} providers={PROVIDERS} /></div>
      <div className="flex min-h-12 flex-wrap items-center gap-x-4 gap-y-1 border-t px-4 py-2.5 text-sm" aria-live="polite">
        <span className="w-20 font-mono text-xs text-muted-foreground tabular-nums">{topology.elapsed.toFixed(1)} ms</span>
        <span className="min-w-0 flex-1">{topology.message}</span>
        {!playing && <span className="flex items-center gap-2 text-xs text-muted-foreground"><StatusBadge status={chosen.status} />{duration(chosen.latency_ms)}, {chosen.attempts} attempt{chosen.attempts === 1 ? "" : "s"}</span>}
      </div>
      <figcaption className="border-t px-4 py-2 text-xs text-muted-foreground">Traces recorded in the Failover Lab on {recording.recorded} against simulated providers, replayed in slow motion. The times are the measured ones.</figcaption>
    </figure>
  );
}

const FEATURES = [
  ["Failover that knows when to stop", "Safe errors are retried, then handed to the next provider. A timeout is never repeated against the same one, and a stream that has started is never spliced with another model's answer."],
  ["Circuit breakers shared by all workers", "When a provider keeps failing, every gateway process stops calling it at once. A single probe tests it before traffic returns."],
  ["Budgets that hold under load", "The highest possible cost is reserved before a call and settled after it. A hundred parallel requests cannot slip past the same limit."],
  ["Routing you can question", "Pick by priority, cost, latency or a weighted score. Every request keeps the candidates, their scores and why each other model was left out."],
  ["Limits for teams and keys", "Requests and tokens per minute, counted in Redis with one atomic script, so the limit is the same for one worker or ten."],
  ["Traces, metrics and logs", "OpenTelemetry spans for each step, Prometheus metrics and six ready Grafana dashboards. Prompts are not stored unless you ask for it."],
] as const;

function Api() {
  const config = useConfig();
  const input = { baseUrl: config.data?.public_api_url ?? "http://localhost:8000", model: "relay/auto", messages: [{ role: "user", content: "Summarize this incident in one sentence." }] };
  return (
    <Tabs defaultValue="python">
      <TabsList><TabsTrigger value="python">Python</TabsTrigger><TabsTrigger value="js">JavaScript</TabsTrigger><TabsTrigger value="curl">cURL</TabsTrigger></TabsList>
      <TabsContent value="python"><CodeBlock title="Official OpenAI SDK" code={pythonSnippet(input)} /></TabsContent>
      <TabsContent value="js"><CodeBlock title="Official OpenAI SDK" code={javascriptSnippet(input)} /></TabsContent>
      <TabsContent value="curl"><CodeBlock title="Terminal" code={curl(input)} /></TabsContent>
    </Tabs>
  );
}

const PIPELINE = [["Authenticate", "API key, scope"], ["Limit", "Requests, tokens"], ["Cache", "Exact match"], ["Route", "Policy, live signals"], ["Reserve", "Budget"], ["Call", "Retry, fall back"], ["Settle", "Ledger, trace"]] as const;

export function LandingPage() {
  const config = useConfig();
  return (
    <>
      <SiteHeader />
      <main>
        <section className="mx-auto max-w-6xl px-5 pt-16 pb-12 sm:pt-24">
          <h1 className="max-w-3xl text-4xl leading-[1.05] font-semibold tracking-[-0.035em] text-balance sm:text-6xl">One gateway for every language model.</h1>
          <p className="mt-5 max-w-xl text-lg text-pretty text-muted-foreground">Route requests across AI providers, recover from outages automatically and control usage from a single self-hosted gateway.</p>
          <div className="mt-8 flex flex-wrap gap-3">
            <DemoButton size="lg" />
            <Button asChild size="lg" variant="outline"><Link href={config.data?.registration_enabled === false ? "/signin" : "/signup"}>Get started</Link></Button>
            {config.data?.github_url && <Button asChild size="lg" variant="ghost"><a href={config.data.github_url}>View on GitHub</a></Button>}
          </div>
          <div className="mt-14"><RoutingDemo /></div>
        </section>

        <section id="features" className="border-t">
          <div className="mx-auto max-w-6xl px-5 py-20">
            <h2 className="max-w-lg text-3xl font-semibold tracking-tight text-balance">Built for the day a provider goes down</h2>
            <dl className="mt-12 grid gap-x-12 gap-y-10 md:grid-cols-2">
              {FEATURES.map(([title, text]) => <div key={title} className="border-t pt-4"><dt className="font-medium">{title}</dt><dd className="mt-2 text-pretty text-muted-foreground">{text}</dd></div>)}
            </dl>
          </div>
        </section>

        <section className="border-t">
          <div className="mx-auto max-w-6xl px-5 py-20">
            <h2 className="text-3xl font-semibold tracking-tight">See where every request and dollar went</h2>
            <p className="mt-3 text-muted-foreground">The dashboard with the demo data set.</p>
            <Image src="/dashboard-dark.png" alt="Relay overview page with request volume, latency percentiles, live activity and provider status" width={1440} height={900} className="mt-10 hidden w-full rounded-lg border dark:block" />
            <Image src="/dashboard-light.png" alt="Relay overview page with request volume, latency percentiles, live activity and provider status" width={1440} height={900} className="mt-10 w-full rounded-lg border dark:hidden" />
          </div>
        </section>

        <section className="border-t">
          <div className="mx-auto grid max-w-6xl gap-12 px-5 py-20 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
            <div>
              <h2 className="text-3xl font-semibold tracking-tight">Change one line</h2>
              <p className="mt-3 text-pretty text-muted-foreground">Relay speaks the OpenAI chat completions API. Point the SDK you already use at it and keep your code.</p>
              <h3 className="mt-10 font-medium">Providers</h3>
              <ul className="mt-3 divide-y border-y text-sm">
                <li className="flex justify-between gap-4 py-2.5"><span>OpenAI</span><span className="text-muted-foreground">Chat Completions API</span></li>
                <li className="flex justify-between gap-4 py-2.5"><span>Anthropic</span><span className="text-muted-foreground">Messages API</span></li>
                <li className="flex justify-between gap-4 py-2.5"><span>Ollama</span><span className="text-muted-foreground">Local models, no cost</span></li>
                <li className="flex justify-between gap-4 py-2.5"><span>Simulated</span><span className="text-muted-foreground">For the demo and tests</span></li>
              </ul>
            </div>
            <div className="min-w-0"><Api /></div>
          </div>
        </section>

        <section id="architecture" className="border-t">
          <div className="mx-auto max-w-6xl px-5 py-20">
            <h2 className="text-3xl font-semibold tracking-tight">What happens to a request</h2>
            <ol className="mt-10 grid gap-px overflow-hidden rounded-lg border bg-border sm:grid-cols-4 lg:grid-cols-7">
              {PIPELINE.map(([name, detail], i) => <li key={name} className="bg-card p-4"><span className="font-mono text-xs text-muted-foreground">{i + 1}</span><p className="mt-3 font-medium">{name}</p><p className="mt-0.5 text-sm text-muted-foreground">{detail}</p></li>)}
              <li aria-hidden className="hidden bg-card sm:block lg:hidden" />
            </ol>
            <p className="mt-6 max-w-2xl text-pretty text-muted-foreground">Gateway workers keep no state of their own. Redis coordinates limits, circuits and budgets between them; PostgreSQL holds the configuration, the request log and the ledger that every spending figure comes from.</p>
          </div>
        </section>
        <section id="self-hosting" className="border-t">
          <div className="mx-auto grid max-w-6xl gap-12 px-5 py-20 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
            <div>
              <h2 className="text-3xl font-semibold tracking-tight">Run it yourself</h2>
              <p className="mt-3 text-pretty text-muted-foreground">Docker Compose starts the gateway, the dashboard, PostgreSQL, Redis and, unless you leave them out, Prometheus, Grafana and tracing. Provider credentials are encrypted and stay on your machine.</p>
              <p className="mt-3 text-pretty text-muted-foreground">The demo needs no provider key and costs nothing: its providers are simulated and labelled as such.</p>
            </div>
            <div className="min-w-0"><CodeBlock title="Terminal" code={`git clone ${config.data?.github_url ?? "https://github.com/raunaksahahere/relay"}.git\ncd relay\nmake demo`} /></div>
          </div>
        </section>
      </main>
      <footer className="border-t"><div className="mx-auto flex max-w-6xl flex-wrap items-center gap-6 px-5 py-8 text-sm text-muted-foreground"><Logo className="text-foreground" /><Link href="/docs" className="hover:text-foreground">Docs</Link><Link href="/#self-hosting" className="hover:text-foreground">Self-hosting</Link><Link href="/signin" className="hover:text-foreground">Sign in</Link>{config.data?.github_url && <a href={config.data.github_url} className="hover:text-foreground">GitHub</a>}</div></footer>
    </>
  );
}
