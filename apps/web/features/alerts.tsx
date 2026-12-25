"use client";

import { Bell, Check, CheckCheck } from "lucide-react";
import { useState } from "react";

import { Badge, Card, EmptyState, Field, Loaded, PageHeader, Select, StatusBadge } from "@/components/common";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { ago, dateTime, label } from "@/lib/format";
import type { Alert, AlertRule } from "@/types/api";

function AlertList({ status, empty }: { status: "live" | "resolved"; empty: string }) {
  const { can } = useTeam();
  const alerts = useTeamQuery<Alert[]>(`/alerts?status=${status}`, { refetchInterval: 10_000 });
  const act = useTeamMutation<{ id: string; action: "acknowledge" | "resolve" }>({ path: (v) => `/alerts/${v.id}/${v.action}`, refresh: ["/alerts", "/analytics"] });
  return (
    <Card>
      <Loaded query={alerts}>
        {(items) => items.length === 0 ? <EmptyState icon={Bell} title={empty} /> : (
          <ul className="divide-y">
            {items.map((a) => (
              <li key={a.id} className="flex flex-wrap items-start gap-x-4 gap-y-2 px-4 py-3.5">
                <div className="min-w-0 flex-1 basis-72">
                  <p className="flex flex-wrap items-center gap-2 text-sm font-medium">{a.title}<StatusBadge status={a.severity} />{a.status !== "open" && <StatusBadge status={a.status} />}</p>
                  <p className="mt-1 text-sm text-muted-foreground">{a.description}</p>
                  <p className="mt-1.5 text-xs text-muted-foreground">First seen {dateTime(a.first_seen_at)}, last {ago(a.last_seen_at)}{a.occurrences > 1 && `, ${a.occurrences} checks in a row`}{a.resolved_at && `, resolved ${ago(a.resolved_at)}`}</p>
                </div>
                {can("manage_alerts") && a.status !== "resolved" && (
                  <div className="flex gap-1.5">
                    {a.status === "open" && <Button variant="outline" size="sm" disabled={act.isPending} onClick={() => act.mutate({ id: a.id, action: "acknowledge" })}><Check /> Acknowledge</Button>}
                    <Button variant="outline" size="sm" disabled={act.isPending} onClick={() => act.mutate({ id: a.id, action: "resolve" })}><CheckCheck /> Resolve</Button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </Loaded>
    </Card>
  );
}

const RULES: Record<string, { text: string; unit?: string; traffic?: boolean }> = {
  provider_unavailable: { text: "A provider fails its health checks" },
  circuit_open: { text: "Repeated failures opened a circuit" },
  high_error_rate: { text: "Too many requests fail", unit: "% failed", traffic: true },
  high_latency: { text: "Successful requests are slow", unit: "ms at P95", traffic: true },
  high_fallback_rate: { text: "Too many requests need a second provider", unit: "% fallbacks", traffic: true },
  budget_warning: { text: "Spending passes a warning threshold of a budget" },
  budget_exhausted: { text: "A budget is used up" },
};

function RuleRow({ rule }: { rule: AlertRule }) {
  const { can } = useTeam();
  const [draft, setDraft] = useState(rule);
  const save = useTeamMutation<Partial<AlertRule>>({ method: "PATCH", path: `/alerts/rules/${rule.id}`, body: (v) => v, refresh: ["/alerts/rules"], success: "Alert rule saved" });
  const info = RULES[rule.kind];
  const disabled = !can("manage_config") || save.isPending;
  const changed = (["severity", "threshold", "window_minutes", "min_requests", "cooldown_minutes"] as const).some((k) => draft[k] !== rule[k]);
  const number = (key: "threshold" | "window_minutes" | "min_requests" | "cooldown_minutes", text: string, min = 1) => (
    <Field label={text} className="w-32">{(p) => <Input {...p} type="number" className="h-8" min={min} disabled={disabled} value={draft[key]} onChange={(e) => setDraft({ ...draft, [key]: Number(e.target.value) })} />}</Field>
  );
  return (
    <li className="px-4 py-4">
      <div className="flex items-start justify-between gap-4">
        <div><p className="text-sm font-medium">{label(rule.kind)}</p><p className="text-sm text-muted-foreground">{info?.text}</p></div>
        <Switch aria-label={`${label(rule.kind)} alerts`} checked={rule.enabled} disabled={disabled} onCheckedChange={(enabled) => save.mutate({ enabled })} />
      </div>
      {rule.enabled && (
        <form className="mt-3 flex flex-wrap items-end gap-3" onSubmit={(e) => { e.preventDefault(); const { severity, threshold, window_minutes, min_requests, cooldown_minutes } = draft; save.mutate({ severity, threshold, window_minutes, min_requests, cooldown_minutes }); }}>
          <Field label="Severity" className="w-32">{(p) => <Select {...p} className="w-full" disabled={disabled} value={draft.severity} onChange={(e) => setDraft({ ...draft, severity: e.target.value as AlertRule["severity"] })}><option value="info">Info</option><option value="warning">Warning</option><option value="critical">Critical</option></Select>}</Field>
          {info?.unit && number("threshold", info.unit, 0)}
          {info?.traffic && number("window_minutes", "Window (min)")}
          {info?.traffic && number("min_requests", "Min. requests")}
          {number("cooldown_minutes", "Cooldown (min)", 0)}
          {changed && <Button type="submit" size="sm" disabled={disabled}>Save</Button>}
        </form>
      )}
    </li>
  );
}

export function AlertsPage() {
  const rules = useTeamQuery<AlertRule[]>("/alerts/rules");
  const live = useTeamQuery<Alert[]>("/alerts?status=live");
  return (
    <>
      <PageHeader title="Alerts" description="Relay checks every rule once a minute. A resolved alert stays quiet for its cooldown before it can open again." />
      <Tabs defaultValue="live">
        <TabsList><TabsTrigger value="live">Active{!!live.data?.length && <Badge>{live.data.length}</Badge>}</TabsTrigger><TabsTrigger value="history">History</TabsTrigger><TabsTrigger value="rules">Rules</TabsTrigger></TabsList>
        <TabsContent value="live" className="pt-2"><AlertList status="live" empty="No active alerts" /></TabsContent>
        <TabsContent value="history" className="pt-2"><AlertList status="resolved" empty="No resolved alerts" /></TabsContent>
        <TabsContent value="rules" className="pt-2"><Card><Loaded query={rules}>{(items) => <ul className="divide-y">{items.map((r) => <RuleRow key={r.id} rule={r} />)}</ul>}</Loaded></Card></TabsContent>
      </Tabs>
    </>
  );
}
