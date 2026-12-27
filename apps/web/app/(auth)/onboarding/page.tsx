"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Check } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { CodeBlock, CopyButton, Field, Rows } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useConfig, useMe } from "@/hooks/use-session";
import { ApiError, api, errorMessage } from "@/lib/api";
import { curl } from "@/lib/snippets";
import { cn } from "@/lib/utils";

function Step({ n, title, done, active, children }: { n: number; title: string; done: boolean; active: boolean; children?: React.ReactNode }) {
  return (
    <li className="flex gap-3.5">
      <span className={cn("mt-px flex size-6 shrink-0 items-center justify-center rounded-full border text-xs font-medium tabular-nums", done ? "border-primary bg-primary text-primary-foreground" : active ? "border-primary text-primary" : "text-muted-foreground")}>
        {done ? <Check className="size-3.5" aria-label="Done" /> : n}
      </span>
      <div className="min-w-0 flex-1 pb-7">
        <p className={cn("leading-6 font-medium", !active && !done && "text-muted-foreground")}>{title}</p>
        {active && <div className="mt-3">{children}</div>}
      </div>
    </li>
  );
}

export default function OnboardingPage() {
  const me = useMe();
  const config = useConfig();
  const router = useRouter();
  const client = useQueryClient();
  const [teamName, setTeamName] = useState("");
  const [key, setKey] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const signedOut = me.error instanceof ApiError && me.error.status === 401;
  useEffect(() => { if (signedOut) router.replace("/signin?next=/onboarding"); }, [signedOut, router]);
  const team = me.data?.teams.at(-1);
  const createTeam = useMutation({
    mutationFn: () => api("/teams", { method: "POST", body: { name: teamName } }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["me"] }),
    onError: (error) => toast.error(errorMessage(error)),
  });
  const createKey = useMutation({
    mutationFn: () => api<{ key: string }>(`/teams/${team!.id}/keys`, { method: "POST", body: { name: "First key", scopes: ["chat", "embeddings", "models"] } }),
    onSuccess: (r) => setKey(r.key),
    onError: (error) => toast.error(errorMessage(error)),
  });
  if (!me.data || !config.data) return <Rows />;
  return (
    <>
      <h1 className="mb-7 text-xl font-semibold tracking-tight">Set up Relay</h1>
      <ol>
        <Step n={1} title={team ? `Team: ${team.name}` : "Create a team"} done={!!team} active={!team}>
          <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); createTeam.mutate(); }}>
            <Field label="Team name">{(p) => <Input {...p} required maxLength={80} value={teamName} onChange={(e) => setTeamName(e.target.value)} />}</Field>
            <Button type="submit" disabled={createTeam.isPending}>Create team</Button>
          </form>
        </Step>
        <Step n={2} title="Create your first API key" done={saved} active={!!team && !saved}>
          {key ? (
            <div className="space-y-3">
              <p className="text-sm text-muted-foreground">Copy this key now. Relay stores only a hash and cannot show it again.</p>
              <div className="flex items-center gap-1 rounded-md border bg-card py-1.5 pr-1.5 pl-3">
                <code className="min-w-0 flex-1 font-mono text-xs break-all" data-testid="new-key">{key}</code>
                <CopyButton text={key} label="Copy API key" />
              </div>
              <Button onClick={() => setSaved(true)}>I have saved it</Button>
            </div>
          ) : (
            <Button disabled={createKey.isPending} onClick={() => createKey.mutate()}>Create key</Button>
          )}
        </Step>
        <Step n={3} title="Connect a provider and send a request" done={false} active={saved}>
          <div className="space-y-4">
            <p className="text-sm text-muted-foreground">Add an OpenAI or Anthropic key, or point Relay at a local Ollama server. Then call it like the OpenAI API:</p>
            <CodeBlock title="cURL" code={curl({ baseUrl: config.data.public_api_url, model: "relay/auto", messages: [{ role: "user", content: "Say hello" }] })} />
            <div className="flex gap-2">
              <Button asChild><Link href="/app/providers">Connect a provider</Link></Button>
              <Button asChild variant="outline"><Link href="/app">Open dashboard</Link></Button>
            </div>
          </div>
        </Step>
      </ol>
    </>
  );
}
