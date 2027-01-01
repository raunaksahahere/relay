"use client";

import { useQueryClient } from "@tanstack/react-query";
import { FlaskConical, HeartPulse, Pause, Play, RotateCcw, Send, Square } from "lucide-react";
import { useMemo, useState } from "react";

import { Badge, Card, CardHeader, Definition, EmptyState, Loaded, PageHeader, Select, SimulatedBadge, StatusBadge } from "@/components/common";
import { TopologyView } from "@/components/topology";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { RequestDetailView, Timeline, Waterfall } from "@/features/trace";
import { useEvents } from "@/hooks/use-events";
import { useReplay } from "@/hooks/use-replay";
import { useConfig, useTeam, useTeamMutation, useTeamQuery } from "@/hooks/use-session";
import { duration, label, money } from "@/lib/format";
import { foldSteps } from "@/lib/topology";
import type { LabEvent, LabState, RequestDetail, RequestRow, TimelineStep } from "@/types/api";

const FAULTS = ["timeout", "http_500", "http_503", "rate_limit", "connection", "high_latency", "mid_stream"];
type LabRequest = Pick<RequestRow, "id" | "created_at" | "status" | "error_code" | "provider" | "latency_ms" | "attempt_count" | "fallback_count" | "cost_micro" | "cache_status">;
interface Entry { key: number; request?: string; step?: TimelineStep; note?: string }

/** What the gateway saved: an answer despite a failure, or no pointless provider call. */
export function outcome(r: Pick<RequestDetail, "status" | "fallback_count" | "attempt_count" | "cache_status" | "error_code">): string {
  if (r.cache_status === "hit") return "Answered from cache, no provider called";
  if (r.status === "success" && r.fallback_count > 0) return "Saved: a second provider answered";
  if (r.status === "success" && r.attempt_count > 1) return "Saved: a retry succeeded";
  if (r.status === "success") return "First provider answered";
  if (r.status === "interrupted") return "Lost midway: part of the answer had already been sent";
  if (r.status === "rate_limited" || r.status === "budget_rejected" || (r.status === "rejected" && !r.attempt_count)) return "Refused before any provider was called";
  return `Failed: ${label(r.error_code).toLowerCase()}`;
}

function Result({ id, breakers, onReplay, onOpen, replaying }: { id: string; breakers: string; onReplay: (steps: TimelineStep[]) => void; onOpen: () => void; replaying: boolean }) {
  const detail = useTeamQuery<RequestDetail>(`/lab/requests/${id}`);
  return (
    <Loaded query={detail}>
      {(r) => (
        <div className="space-y-5 px-4 pb-4" data-testid="lab-result">
          <div><StatusBadge status={r.status} /><p className="mt-2 text-sm font-medium">{outcome(r)}</p></div>
          <Definition items={[["Answered by", r.status === "success" ? (r.provider ?? "–") : "–"], ["Total latency", duration(r.latency_ms)], ["Attempts", r.attempt_count], ["Cost", `${money(r.cost_micro)} (${label(r.cost_status).toLowerCase()})`], ["Circuits", breakers]]} />
          {r.attempts.length > 0 && <Waterfall total={r.latency_ms ?? 0} overhead={r.overhead_ms} attempts={r.attempts} />}
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" disabled={replaying} onClick={() => onReplay(r.timeline)}><Play /> Replay trace</Button>
            <Button size="sm" variant="ghost" onClick={onOpen}>Full details</Button>
          </div>
        </div>
      )}
    </Loaded>
  );
}

function LabConsole({ lab }: { lab: LabState }) {
  const { team } = useTeam();
  const client = useQueryClient();
  const [entries, setEntries] = useState<Entry[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [rps, setRps] = useState("2");
  const [faultFor, setFaultFor] = useState(lab.providers[0]?.slug ?? "");
  const [fault, setFault] = useState("timeout");
  const replay = useReplay();
  const recent = useTeamQuery<LabRequest[]>("/lab/requests");
  const refresh = ["/lab"];
  const refreshLab = () => client.invalidateQueries({ predicate: ({ queryKey: [, id, key] }) => id === team.id && typeof key === "string" && key.startsWith("/lab") });

  const connected = useEvents<LabEvent>(`/teams/${team.id}/lab/events`, (event) => {
    if (event.type === "request") {
      setSelected(event.request_id);
      void refreshLab();
      return;
    }
    if (event.type === "step" && event.stage === "received") replay.stop();
    setEntries((old) => {
      const key = (old.at(-1)?.key ?? 0) + 1;
      const entry: Entry = event.type === "step" ? { key, request: event.request_id, step: event } : { key, note: event.message };
      return [...old.slice(-199), entry];
    });
  });

  const scenario = useTeamMutation<string>({ path: (name) => `/lab/scenarios/${name}`, refresh });
  const send = useTeamMutation<boolean>({ path: "/lab/send", body: (stream) => ({ stream }), refresh });
  const inject = useTeamMutation({ path: "/lab/fault", body: () => ({ provider: faultFor, mode: fault }), refresh });
  const recover = useTeamMutation({ path: "/lab/recover", body: () => ({}), refresh });
  const reset = useTeamMutation({ path: "/lab/reset", refresh });
  const start = useTeamMutation({ path: "/lab/traffic", body: () => ({ rps: Number(rps), seconds: 60 }), refresh });
  const stop = useTeamMutation({ method: "DELETE", path: "/lab/traffic", refresh });
  // A reset clears faults and events, so nothing else may start before it is done.
  const busy = scenario.isPending || reset.isPending;

  const live = useMemo(() => {
    const last = entries.findLast((e) => e.step)?.request;
    return entries.flatMap((e) => (e.step && e.request === last ? [e.step] : []));
  }, [entries]);
  const topology = foldSteps(replay.visible ?? live);
  // While a scenario runs, an older result would look like its outcome.
  const shown = selected ?? (busy ? null : (recent.data?.[0]?.id ?? null));
  const breakers = lab.providers.some((p) => p.breaker !== "closed") ? lab.providers.filter((p) => p.breaker !== "closed").map((p) => `${p.slug} ${label(p.breaker).toLowerCase()}`).join(", ") : "All closed";

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader title="Request path" hint={replay.visible ? "Replaying a recorded trace, slowed down so that each step is visible" : `Priority routing, ${duration(lab.policy.attempt_timeout_ms)} per attempt, ${duration(lab.policy.deadline_ms)} in total`} actions={
          <>
            {replay.visible && <Button size="xs" variant="outline" onClick={replay.stop}><Square /> Back to live</Button>}
            <Badge tone={connected ? "good" : "neutral"} dot>{connected ? "Live events" : "Connecting"}</Badge><SimulatedBadge />
          </>
        } />
        <div className="overflow-x-auto px-4 pb-2" tabIndex={0} role="region" aria-label="Provider topology"><TopologyView topology={topology} providers={lab.providers.map((p) => ({ ...p, note: p.latency_ms == null ? undefined : `Circuit closed, ${duration(p.latency_ms)}` }))} /></div>
        <p className="min-h-9 border-t px-4 py-2 text-sm" aria-live="polite" data-testid="lab-message">
          {topology.message ? <><span className="mr-3 font-mono text-xs text-muted-foreground tabular-nums">{topology.elapsed.toFixed(1)} ms</span>{topology.message}</> : <span className="text-muted-foreground">Run a scenario or send a request.</span>}
        </p>
        <div className="flex flex-wrap items-center gap-2 border-t p-3">
          <Button size="sm" disabled={busy || send.isPending} onClick={() => send.mutate(false)}><Send /> Send one request</Button>
          <Button size="sm" variant="outline" disabled={busy || send.isPending} onClick={() => send.mutate(true)}>Send streamed</Button>
          <span className="mx-1 hidden h-5 w-px bg-border sm:block" aria-hidden />
          {lab.traffic ? <Button size="sm" variant="outline" disabled={stop.isPending} onClick={() => stop.mutate()}><Pause /> Pause traffic</Button> : <Button size="sm" variant="outline" disabled={busy || start.isPending} onClick={() => start.mutate()}><Play /> Start traffic</Button>}
          <Select aria-label="Traffic rate" value={rps} disabled={!!lab.traffic} onChange={(e) => setRps(e.target.value)}><option value="1">1 request/s</option><option value="2">2 requests/s</option><option value="5">5 requests/s</option><option value="10">10 requests/s</option></Select>
          <span className="mx-1 hidden h-5 w-px bg-border sm:block" aria-hidden />
          <Select aria-label="Provider to break" value={faultFor} onChange={(e) => setFaultFor(e.target.value)}>{lab.providers.map((p) => <option key={p.slug}>{p.slug}</option>)}</Select>
          <Select aria-label="Fault" value={fault} onChange={(e) => setFault(e.target.value)}>{FAULTS.map((f) => <option key={f} value={f}>{label(f)}</option>)}</Select>
          <Button size="sm" variant="outline" disabled={busy || inject.isPending} onClick={() => inject.mutate()}>Inject fault</Button>
          <span className="ml-auto flex gap-2">
            <Button size="sm" variant="outline" disabled={busy || recover.isPending} onClick={() => recover.mutate()}><HeartPulse /> Recover all</Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => { reset.mutate(undefined, { onSuccess: () => { setEntries([]); setSelected(null); replay.stop(); } }); }}><RotateCcw /> Reset</Button>
          </span>
        </div>
      </Card>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[18rem_minmax(0,1fr)_22rem]">
        <Card>
          <CardHeader title="Scenarios" hint="Each starts from a clean state" />
          <ul className="max-h-[44rem] overflow-y-auto px-2 pb-2">
            {lab.scenarios.map((s) => (
              <li key={s.id}>
                <button type="button" disabled={busy} onClick={() => { replay.stop(); setEntries([]); setSelected(null); scenario.mutate(s.id); }}
                  className="w-full rounded-md px-2 py-2 text-left outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50">
                  <span className="flex items-center justify-between text-sm">{s.title}{scenario.isPending && scenario.variables === s.id && <span className="text-xs text-primary">Running</span>}</span>
                  <span className="mt-0.5 block text-xs text-muted-foreground">{s.description}</span>
                </button>
              </li>
            ))}
          </ul>
        </Card>
        <Card className="min-w-0">
          <CardHeader title={replay.visible ? "Replayed events" : "Event timeline"} hint="Measured milliseconds since each request arrived" />
          <div className="flex max-h-[44rem] flex-col-reverse overflow-y-auto px-4 pb-4">
            <div>
              {replay.visible ? <Timeline steps={replay.visible} /> : entries.length === 0 ? <EmptyState icon={FlaskConical} title="No events yet">Pick a scenario on the left. Every line that appears here is emitted by the gateway as it happens.</EmptyState> : entries.map((e) => e.step ? (
                <div key={e.key}>{e.step.stage === "received" && <p className="mt-2 mb-1.5 border-t pt-2 font-mono text-[11px] text-muted-foreground">request {e.request?.slice(0, 8)}</p>}<Timeline steps={[e.step]} /></div>
              ) : <p key={e.key} className="my-2 text-sm font-medium">{e.note}</p>)}
            </div>
          </div>
        </Card>
        <div className="space-y-4">
          <Card>
            <CardHeader title="Result" hint="Last request" />
            {shown ? <Result key={shown} id={shown} breakers={breakers} replaying={replay.playing} onReplay={replay.play} onOpen={() => setOpen(true)} /> : <p className="px-4 pb-5 text-sm text-muted-foreground">{scenario.isPending ? "Waiting for the first request to finish." : "Latency, attempts and cost appear here."}</p>}
          </Card>
          {!!recent.data?.length && (
            <Card>
              <CardHeader title="Recent lab requests" />
              <ul className="pb-2">{recent.data.slice(0, 8).map((r) => (
                <li key={r.id}><button type="button" aria-pressed={r.id === shown} onClick={() => setSelected(r.id)} className="flex h-9 w-full items-center gap-2 px-4 text-left text-xs outline-none hover:bg-accent focus-visible:bg-accent aria-pressed:bg-accent"><StatusBadge status={r.status} /><span className="min-w-0 flex-1 truncate text-muted-foreground">{r.cache_status === "hit" ? "cache" : (r.provider ?? "–")}</span><span className="tabular-nums">{duration(r.latency_ms)}</span></button></li>))}</ul>
            </Card>
          )}
        </div>
      </div>
      <Sheet open={open && !!shown} onOpenChange={setOpen}><SheetContent className="w-full gap-0 overflow-y-auto sm:max-w-xl"><SheetHeader><SheetTitle>Lab request</SheetTitle><SheetDescription className="sr-only">Summary, routing decision, timeline and cost</SheetDescription></SheetHeader><div className="px-4 pb-8">{shown && <RequestDetailView key={shown} path={`/lab/requests/${shown}`} />}</div></SheetContent></Sheet>
    </div>
  );
}

export function LabPage() {
  const { can } = useTeam();
  const config = useConfig();
  const enabled = can("use_lab") && config.data?.lab_enabled === true;
  const lab = useTeamQuery<LabState>("/lab", { enabled, refetchInterval: 1_500 });
  return (
    <>
      <PageHeader title="Failover Lab" description="Break a provider and watch Relay recover. Providers are simulated; routing, circuit breakers, limits and budgets are the production code, in a sandbox apart from your team's data." />
      {enabled ? <Loaded query={lab}>{(state) => <LabConsole lab={state} />}</Loaded> : config.data && <Card><EmptyState icon={FlaskConical} title="The lab is not available">{can("use_lab") ? "It is switched off on this instance (RELAY_LAB_ENABLED)." : "Your role does not include the Failover Lab."}</EmptyState></Card>}
    </>
  );
}
