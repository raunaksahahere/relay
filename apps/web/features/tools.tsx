"use client";

import { RefreshCw, Trash2, Wrench } from "lucide-react";
import { useState } from "react";

import { Badge, Card, CardHeader, Confirm, EmptyState, Field, Loaded, PageHeader, StatusBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { count, dateTime, duration, label } from "@/lib/format";
import { size } from "@/lib/images";
import type { OfferedTool, ToolCallRecord, ToolGrant, ToolServer } from "@/types/api";

const KIND: Record<ToolServer["kind"], string> = { mcp: "MCP server", searxng: "Web search", documents: "Text from PDF and text files" };

export type Offer = OfferedTool & { state: "new" | "granted" | "changed" };

/** What a server offers next to what the team has: a definition that differs needs another look. */
export function offers(tools: OfferedTool[], grants: ToolGrant[], server: string): Offer[] {
  return tools.map((t) => {
    const own = grants.find((g) => g.server === server && g.name === t.name);
    return { ...t, state: !own ? "new" : own.digest === t.digest ? "granted" : "changed" };
  });
}

function GrantDialog({ server, tool, current, onClose }: { server: ToolServer; tool: OfferedTool; current: number; onClose: () => void }) {
  const [perDay, setPerDay] = useState(String(current));
  const grant = useTeamMutation({ method: "PUT", path: "/tools", body: () => ({ server: server.id, tool: tool.name, digest: tool.digest, calls_per_day: Number(perDay) }), success: "Tool granted", refresh: ["/tools"] });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto">
        <DialogHeader><DialogTitle>Grant {tool.name}</DialogTitle><DialogDescription>Every key of this team with the scope “tools” may then call it. Relay cannot know what the tool does: this is what {server.name} says about it.</DialogDescription></DialogHeader>
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); grant.mutate(undefined, { onSuccess: onClose }); }}>
          <p className="max-h-48 overflow-y-auto rounded-md border p-3 text-sm break-words whitespace-pre-wrap" tabIndex={0}>{tool.description || "No description."}</p>
          <details><summary className="cursor-pointer text-sm">Arguments</summary><pre className="mt-2 max-h-48 overflow-auto rounded-md border p-3 font-mono text-xs" tabIndex={0}>{JSON.stringify(tool.input_schema, null, 2)}</pre></details>
          <Field label="Calls per day" hint="For the whole team. Resets at midnight UTC.">{(p) => <Input {...p} type="number" required min={1} max={1000000} value={perDay} onChange={(e) => setPerDay(e.target.value)} />}</Field>
          <DialogFooter><Button type="submit" disabled={grant.isPending}>Grant tool</Button></DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function ServerCard({ server, grants }: { server: ToolServer; grants: ToolGrant[] }) {
  const { can } = useTeam();
  const manage = can("manage_config");
  // Asked for on a click, because it calls the server.
  const [open, setOpen] = useState(false);
  const [granting, setGranting] = useState<OfferedTool | null>(null);
  const offered = useTeamQuery<OfferedTool[]>(`/tools/servers/${server.id}`, { enabled: open && manage });
  return (
    <Card>
      <CardHeader title={server.name} hint={KIND[server.kind]} actions={manage && <Button size="sm" variant="outline" disabled={offered.isFetching} onClick={() => (open ? void offered.refetch() : setOpen(true))}><RefreshCw /> {open ? "Reload" : "Show tools"}</Button>} />
      {open && <Loaded query={offered}>{(tools) => tools.length === 0 ? <p className="px-4 pb-4 text-sm text-muted-foreground">The server offers no tool that Relay can call.</p> : (
        <ul className="divide-y border-t">{offers(tools, grants, server.id).map((t) => (
          <li key={t.name} className="flex flex-wrap items-start justify-between gap-3 px-4 py-3 text-sm">
            <div className="min-w-0 flex-1"><p className="flex flex-wrap items-center gap-2"><code className="break-all">{t.name}</code>{t.state === "granted" && <Badge tone="good">Granted</Badge>}{t.state === "changed" && <Badge tone="warn">Changed since it was granted</Badge>}</p><p className="mt-1 line-clamp-2 text-xs text-muted-foreground">{t.description}</p></div>
            <Button size="sm" variant="outline" aria-label={`${t.state === "new" ? "Grant" : t.state === "changed" ? "Review" : "Change quota of"} ${t.name}`} onClick={() => setGranting(t)}>{t.state === "new" ? "Grant" : t.state === "changed" ? "Review" : "Change quota"}</Button>
          </li>))}</ul>)}</Loaded>}
      {granting && <GrantDialog server={server} tool={granting} current={grants.find((g) => g.server === server.id && g.name === granting.name)?.calls_per_day ?? 100} onClose={() => setGranting(null)} />}
    </Card>
  );
}

export function ToolsPage() {
  const { can } = useTeam();
  const manage = can("manage_config");
  const tools = useTeamQuery<{ servers: ToolServer[]; grants: ToolGrant[] }>("/tools");
  const calls = useTeamQuery<ToolCallRecord[]>("/tools/calls");
  const [revoking, setRevoking] = useState<ToolGrant | null>(null);
  const revoke = useTeamMutation<string>({ method: "DELETE", path: (id) => `/tools/${id}`, success: "Tool revoked", refresh: ["/tools"] });
  return (
    <>
      <PageHeader title="Tools" description="Tools that keys with the scope “tools” may call through Relay. A model never starts one: your application decides whether to call what a model asks for." />
      <Loaded query={tools}>{({ servers, grants }) => (
        <div className="space-y-4">
          {servers.length === 0 && grants.length === 0 && <Card><EmptyState icon={Wrench} title="No tool servers">Whoever runs this installation approves servers in its configuration. See the guide on tools in the documentation.</EmptyState></Card>}
          {grants.length > 0 && <Card>
            <CardHeader title="Granted" hint="Usage of the last 30 days" />
            <ul className="divide-y pb-1 text-sm">{grants.map((g) => (
              <li key={g.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2.5">
                <span className="min-w-0 flex-1"><code className="break-all">{g.server}/{g.name}</code>{!g.available && <Badge tone="warn" className="ml-2">Server removed</Badge>}</span>
                <span className="text-xs text-muted-foreground tabular-nums">{count(g.usage.today)} of {count(g.calls_per_day)} today · {count(g.usage.calls)} calls, {count(g.usage.failed)} failed, {size(g.usage.bytes)}{g.usage.latency_ms != null && `, ${duration(g.usage.latency_ms)} on average`}</span>
                {manage && <Button variant="ghost" size="icon-sm" aria-label={`Revoke ${g.name}`} onClick={() => setRevoking(g)}><Trash2 /></Button>}
              </li>))}</ul>
          </Card>}
          {servers.map((s) => <ServerCard key={s.id} server={s} grants={grants} />)}
          {grants.length > 0 && <Card>
            <CardHeader title="Recent calls" hint="Arguments and results are not kept." />
            <Loaded query={calls}>{(rows) => rows.length === 0 ? <p className="px-4 pb-5 text-sm text-muted-foreground">No tool has been called yet.</p> : (
              <ul className="divide-y pb-1 text-sm">{rows.map((c) => (
                <li key={c.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2">
                  <span className="text-muted-foreground tabular-nums">{dateTime(c.created_at)}</span><code className="min-w-0 flex-1 truncate text-xs">{c.server}/{c.tool}</code>
                  <span className="text-xs text-muted-foreground">{c.api_key_name ?? "Deleted key"}</span><span className="text-xs tabular-nums">{duration(c.latency_ms)}</span>
                  <StatusBadge status={c.status} text={c.error_code ? label(c.error_code) : undefined} />
                </li>))}</ul>)}</Loaded>
          </Card>}
        </div>)}</Loaded>
      <Confirm open={!!revoking} onOpenChange={(o) => !o && setRevoking(null)} title={`Revoke ${revoking?.name}?`} action="Revoke tool" pending={revoke.isPending} onConfirm={() => revoke.mutate(revoking!.id, { onSettled: () => setRevoking(null) })}>No key can call it from the next call on.</Confirm>
    </>
  );
}
