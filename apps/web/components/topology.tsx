"use client";

import { label } from "@/lib/format";
import type { PathState, Topology } from "@/lib/topology";
import { cn } from "@/lib/utils";
import type { BreakerState } from "@/types/api";

export interface TopologyProvider {
  slug: string; name: string; breaker: BreakerState; note?: string; fault?: string | null;
}

const LINE: Record<PathState, string> = {
  idle: "stroke-border", active: "stroke-primary", ok: "stroke-primary", failed: "stroke-destructive", skipped: "stroke-warning",
};
const WORD: Record<PathState, string> = { idle: "Idle", active: "In use", ok: "Answered", failed: "Failed", skipped: "Skipped" };

function Path({ d, state }: { d: string; state: PathState }) {
  return (
    <g className="fill-none">
      <path d={d} className={cn("transition-colors", LINE[state])} strokeWidth={state === "idle" ? 1.5 : 2} strokeDasharray={state === "failed" || state === "skipped" ? "5 5" : undefined} />
      {state === "active" && <path d={d} className="animate-[flow_0.7s_linear_infinite] stroke-primary" strokeWidth={5} strokeLinecap="round" strokeDasharray="1 21" />}
    </g>
  );
}

function Node({ x, y, w, title, sub, state = "idle", tone }: { x: number; y: number; w: number; title: string; sub?: string; state?: PathState; tone?: string }) {
  return (
    <g transform={`translate(${x} ${y})`}>
      <rect x={0} y={-27} width={w} height={54} rx={8} className={cn("fill-card transition-colors", state === "idle" ? "stroke-input" : LINE[state])} strokeWidth={1.5} />
      <text x={14} y={sub ? -3 : 5} className="fill-foreground text-[13px] font-medium">{title}</text>
      {sub && <text x={14} y={14} className={cn("text-[11px]", tone ?? "fill-muted-foreground")}>{sub}</text>}
    </g>
  );
}

const Y = [52, 132, 212];
/** Paths share a trunk, so the live one is drawn last. */
const ORDER: Record<PathState, number> = { idle: 0, skipped: 1, failed: 2, ok: 3, active: 4 };

/** Client, gateway, router and providers. Every color comes from a recorded event or live state. */
export function TopologyView({ topology, providers, className }: { topology: Topology; providers: TopologyProvider[]; className?: string }) {
  const state = (p: TopologyProvider): PathState => topology.providers[p.slug] ?? "idle";
  const summary = providers.map((p) => `${p.name}: ${WORD[topology.providers[p.slug] ?? "idle"]}, circuit ${label(p.breaker).toLowerCase()}`).join(". ");
  return (
    <svg viewBox="0 0 860 264" className={cn("h-auto w-full min-w-[640px]", className)} role="img" aria-label={`Request path. ${topology.message}. ${summary}`}>
      <Path d="M116 132H176" state={topology.ingress} />
      <Path d="M306 132H366" state={topology.routing} />
      {providers.map((p, i) => ({ p, y: Y[i]! })).sort((a, b) => ORDER[state(a.p)] - ORDER[state(b.p)]).map(({ p, y }) => {
        const d = y === 132 ? "M506 132H610" : `M506 132H540Q558 132 558 ${y < 132 ? 114 : 150}V${y < 132 ? y + 18 : y - 18}Q558 ${y} 576 ${y}H610`;
        return <Path key={p.slug} d={d} state={state(p)} />;
      })}
      <Node x={6} y={132} w={110} title="Client" sub="Application" state={topology.ingress === "failed" ? "failed" : "idle"} />
      <Node x={176} y={132} w={130} title="Gateway" sub="Limits and cache" state={topology.ingress} />
      <Node x={366} y={132} w={140} title="Routing engine" sub="Policy and budget" state={topology.routing} />
      {providers.map((p, i) => {
        const now = state(p);
        const sub = p.breaker !== "closed" ? `Circuit ${label(p.breaker).toLowerCase()}` : p.fault ? `Fault: ${label(p.fault).toLowerCase()}` : now === "idle" ? (p.note ?? "Circuit closed") : WORD[now];
        const tone = p.breaker === "open" ? "fill-destructive" : p.breaker === "half_open" || p.fault ? "fill-warning" : undefined;
        return <Node key={p.slug} x={610} y={Y[i]!} w={244} title={p.name} sub={sub} state={now} tone={tone} />;
      })}
    </svg>
  );
}
