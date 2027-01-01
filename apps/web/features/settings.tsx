"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useTheme } from "next-themes";
import { useState } from "react";
import { toast } from "sonner";

import { Card, CardHeader, Confirm, Definition, Field, Loaded, PageHeader, Select } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SemanticCaches } from "@/features/semantic-cache";
import { useMe, useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { api, errorMessage } from "@/lib/api";
import { ago, count, money } from "@/lib/format";

function Row({ id, title, hint, children }: { id?: string; title: string; hint?: string; children: React.ReactNode }) {
  return <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 px-4 py-3.5"><div className="max-w-md"><Label htmlFor={id}>{title}</Label>{hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}</div>{children}</div>;
}

function Profile() {
  const { me } = useTeam();
  const client = useQueryClient();
  const { theme, setTheme } = useTheme();
  const [name, setName] = useState(me.user.name);
  const save = useMutation({
    mutationFn: (body: Record<string, string>) => api("/auth/me", { method: "PATCH", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["me"] }),
    onError: (e) => toast.error(errorMessage(e)),
  });
  return (
    <Card>
      <CardHeader title="Profile" />
      <div className="divide-y">
        <Row id="name" title="Name"><form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); save.mutate({ name }, { onSuccess: () => toast.success("Name saved") }); }}><Input id="name" className="h-8 w-52" required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />{name !== me.user.name && <Button size="sm" type="submit" disabled={save.isPending}>Save</Button>}</form></Row>
        <Row title="Email"><span className="text-sm text-muted-foreground">{me.user.email}</span></Row>
        <Row id="theme" title="Theme"><Select id="theme" value={theme} onChange={(e) => { setTheme(e.target.value); save.mutate({ theme: e.target.value }); }}><option value="dark">Dark</option><option value="light">Light</option><option value="system">Same as system</option></Select></Row>
        <Row id="notify" title="Alert pop-ups" hint="Shown while the dashboard is open, for alerts of this severity and above."><Select id="notify" value={me.user.preferences.notify_severity ?? "warning"} onChange={(e) => save.mutate({ notify_severity: e.target.value })}><option value="info">All alerts</option><option value="warning">Warning and critical</option><option value="critical">Critical only</option><option value="none">Off</option></Select></Row>
      </div>
    </Card>
  );
}

interface Session { id: string; user_agent: string; ip: string; created_at: string; last_seen_at: string; current: boolean }

function browser(agent: string): string {
  const name = /Edg\//.test(agent) ? "Edge" : /Firefox\//.test(agent) ? "Firefox" : /Chrome\//.test(agent) ? "Chrome" : /Safari\//.test(agent) ? "Safari" : agent.split("/")[0] || "Unknown client";
  const os = /Windows/.test(agent) ? "Windows" : /Android/.test(agent) ? "Android" : /iPhone|iPad/.test(agent) ? "iOS" : /Mac OS/.test(agent) ? "macOS" : /Linux/.test(agent) ? "Linux" : "";
  return os ? `${name} on ${os}` : name;
}

function Security() {
  const me = useMe();
  const client = useQueryClient();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const sessions = useQuery({ queryKey: ["sessions"], queryFn: () => api<Session[]>("/auth/sessions") });
  const change = useMutation({
    mutationFn: () => api("/auth/password", { method: "POST", body: { current_password: current, new_password: next } }),
    onSuccess: async () => { toast.success("Password changed. Other sessions are signed out."); setCurrent(""); setNext(""); await me.refetch(); await client.invalidateQueries({ queryKey: ["sessions"] }); },
    onError: (e) => toast.error(errorMessage(e)),
  });
  const end = useMutation({
    mutationFn: (id: string) => api(`/auth/sessions/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["sessions"] }), onError: (e) => toast.error(errorMessage(e)),
  });
  return (
    <div className="space-y-4">
      {me.data?.user.is_demo ? <Card><CardHeader title="Password" /><p className="px-4 pb-5 text-sm text-muted-foreground">The demo account has no password.</p></Card> : (
        <Card><CardHeader title="Password" /><form className="max-w-sm space-y-4 px-4 pb-4" onSubmit={(e) => { e.preventDefault(); change.mutate(); }}>
          <Field label="Current password">{(p) => <Input {...p} type="password" required autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} />}</Field>
          <Field label="New password" hint="At least 10 characters.">{(p) => <Input {...p} type="password" required minLength={10} autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} />}</Field>
          <Button type="submit" disabled={change.isPending}>Change password</Button>
        </form></Card>
      )}
      <Card><CardHeader title="Sessions" /><Loaded query={sessions}>{(rows) => <ul className="divide-y">{rows.map((s) => (
        <li key={s.id} className="flex items-center gap-4 px-4 py-3 text-sm"><div className="min-w-0 flex-1"><p>{browser(s.user_agent)}{s.current && <span className="text-muted-foreground"> (this session)</span>}</p><p className="text-xs text-muted-foreground">{s.ip}, active {ago(s.last_seen_at)}</p></div>{!s.current && <Button variant="outline" size="sm" disabled={end.isPending} onClick={() => end.mutate(s.id)}>Sign out</Button>}</li>))}</ul>}</Loaded></Card>
    </div>
  );
}

function TeamSettings() {
  const { team, can } = useTeam();
  const client = useQueryClient();
  const [name, setName] = useState(team.name);
  const [days, setDays] = useState(String(team.log_retention_days));
  const [askContent, setAskContent] = useState(false);
  const locked = !can("manage_team");
  const save = useTeamMutation<Record<string, unknown>>({ method: "PATCH", path: "", body: (v) => v, success: "Team settings saved" });
  const submit = (body: Record<string, unknown>) => save.mutate(body, { onSuccess: () => client.invalidateQueries({ queryKey: ["me"] }) });
  return (
    <Card>
      <CardHeader title="Team" hint={locked ? "Only an owner can change these." : undefined} />
      <div className="divide-y">
        <Row id="team" title="Team name"><form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); submit({ name }); }}><Input id="team" className="h-8 w-52" required maxLength={80} disabled={locked} value={name} onChange={(e) => setName(e.target.value)} />{name !== team.name && <Button size="sm" type="submit" disabled={save.isPending}>Save</Button>}</form></Row>
        <Row id="retention" title="Keep request logs for" hint="Older logs are deleted daily. Charges stay in the usage ledger, so spending history remains correct."><form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); submit({ log_retention_days: Number(days) }); }}><Input id="retention" type="number" min={1} max={365} className="h-8 w-20" disabled={locked} value={days} onChange={(e) => setDays(e.target.value)} /><span className="text-sm">days</span>{days !== String(team.log_retention_days) && <Button size="sm" type="submit" disabled={save.isPending}>Save</Button>}</form></Row>
        <Row id="content" title="Store prompts and answers" hint="Off by default. When on, content is kept with the request log and visible to owners and admins."><Switch id="content" checked={team.log_content} disabled={locked || save.isPending} onCheckedChange={(on) => (on ? setAskContent(true) : submit({ log_content: false }))} /></Row>
        <Row id="local" title="Local models only" hint="Never send a request of this team to a cloud provider."><Switch id="local" checked={team.local_only} disabled={locked || save.isPending} onCheckedChange={(on) => submit({ local_only: on })} /></Row>
        <Row id="mcp" title="MCP server for assistants" hint="Lets keys with the read scope ask for spending, budgets, models and request metadata at /mcp. Never content, and nothing can be changed."><Switch id="mcp" checked={team.mcp_enabled} disabled={locked || save.isPending} onCheckedChange={(on) => submit({ mcp_enabled: on })} /></Row>
        <Row title="Providers and credentials"><Button asChild size="sm" variant="outline"><Link href="/app/providers">Open providers</Link></Button></Row>
      </div>
      <Confirm open={askContent} onOpenChange={setAskContent} title="Store prompts and answers?" action="Store content" pending={save.isPending} onConfirm={() => { submit({ log_content: true }); setAskContent(false); }}>Everything your applications send and receive is saved in the database for {team.log_retention_days} days, including personal data they contain.</Confirm>
    </Card>
  );
}

interface CacheInfo { enabled: boolean; ttl_seconds: number; entries: number; hits_30d: number; misses_30d: number; estimated_saved_micro_30d: number }

function Cache() {
  const { can } = useTeam();
  const manage = can("manage_config");
  const cache = useTeamQuery<CacheInfo>("/cache");
  const [ttl, setTtl] = useState<string | null>(null);
  const [clearing, setClearing] = useState(false);
  const save = useTeamMutation<Record<string, unknown>>({ method: "PATCH", path: "/cache", body: (v) => v, success: "Cache settings saved" });
  const clear = useTeamMutation({ method: "DELETE", path: "/cache", success: "Cache cleared", refresh: ["/cache"] });
  return (
    <Card>
      <CardHeader title="Response cache" />
      <Loaded query={cache}>{(c) => (
        <>
          <div className="divide-y">
            <Row id="cache-on" title="Reuse identical answers" hint="Applies to requests with temperature 0, or that ask for it. Hits cost nothing but still count against rate limits."><Switch id="cache-on" checked={c.enabled} disabled={!manage || save.isPending} onCheckedChange={(on) => save.mutate({ cache_enabled: on })} /></Row>
            <Row id="ttl" title="Keep answers for"><form className="flex items-center gap-2" onSubmit={(e) => { e.preventDefault(); save.mutate({ cache_ttl_seconds: Number(ttl) }, { onSuccess: () => setTtl(null) }); }}><Input id="ttl" type="number" min={1} max={604800} className="h-8 w-24" disabled={!manage} value={ttl ?? c.ttl_seconds} onChange={(e) => setTtl(e.target.value)} /><span className="text-sm">seconds</span>{ttl !== null && ttl !== String(c.ttl_seconds) && <Button size="sm" type="submit" disabled={save.isPending}>Save</Button>}</form></Row>
          </div>
          <Definition className="border-t p-4" items={[["Stored answers", count(c.entries)], ["Hits (30 days)", count(c.hits_30d)], ["Misses (30 days)", count(c.misses_30d)], ["Estimated savings (30 days)", money(c.estimated_saved_micro_30d)]]} />
          {manage && <div className="border-t p-4"><Button variant="outline" size="sm" disabled={c.entries === 0} onClick={() => setClearing(true)}>Clear cache</Button></div>}
        </>
      )}</Loaded>
      <Confirm open={clearing} onOpenChange={setClearing} title="Clear the cache?" action="Clear cache" pending={clear.isPending} onConfirm={() => clear.mutate(undefined, { onSettled: () => setClearing(false) })}>The next identical requests go to a provider again and are charged.</Confirm>
    </Card>
  );
}

export function SettingsPage() {
  const { team } = useTeam();
  return (
    <>
      <PageHeader title="Settings" />
      <Tabs defaultValue="profile" className="max-w-3xl">
        <TabsList><TabsTrigger value="profile">Profile</TabsTrigger><TabsTrigger value="security">Security</TabsTrigger><TabsTrigger value="team">Team</TabsTrigger><TabsTrigger value="cache">Cache</TabsTrigger></TabsList>
        <TabsContent value="profile" className="pt-2"><Profile /></TabsContent>
        <TabsContent value="security" className="pt-2"><Security /></TabsContent>
        <TabsContent value="team" className="pt-2"><TeamSettings key={team.id} /></TabsContent>
        <TabsContent value="cache" className="space-y-4 pt-2"><Cache key={team.id} /><SemanticCaches key={`semantic ${team.id}`} /></TabsContent>
      </Tabs>
    </>
  );
}
