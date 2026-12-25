import type { TimelineStep } from "@/types/api";

export type PathState = "idle" | "active" | "ok" | "failed" | "skipped";

export interface Topology {
  /** client to gateway, gateway to router, then one path per provider slug */
  ingress: PathState;
  routing: PathState;
  providers: Record<string, PathState>;
  /** What the request is doing right now, in the trace's own words. */
  message: string;
  elapsed: number;
  finished: boolean;
}

export const IDLE: Topology = { ingress: "idle", routing: "idle", providers: {}, message: "", elapsed: 0, finished: false };

const FINAL = new Set(["completed", "settled", "rejected", "interrupted"]);

/** Folds recorded steps into what each path shows. Nothing moves without an event. */
export function applyStep(state: Topology, step: TimelineStep): Topology {
  const next: Topology = {
    ...state, providers: { ...state.providers }, message: step.message, elapsed: step.t,
    finished: state.finished || FINAL.has(step.stage),
  };
  const provider = step.provider;
  switch (step.stage) {
    case "received":
      return { ...IDLE, ingress: "active", message: step.message, elapsed: step.t };
    case "rejected":
      if (state.routing === "idle") next.ingress = "failed";
      else next.routing = "failed";
      break;
    case "cache":
      if (step.message === "Cache hit") next.ingress = "ok";
      break;
    case "excluded":
      if (provider) next.providers[provider] = "skipped";
      break;
    case "routing":
      next.ingress = "ok";
      next.routing = step.status === "error" ? "failed" : "active";
      break;
    case "attempt":
      next.routing = "ok";
      if (provider) next.providers[provider] = "active";
      break;
    case "attempt_failed":
    case "interrupted":
      if (provider) next.providers[provider] = "failed";
      break;
    case "response":
      if (provider) next.providers[provider] = "ok";
      break;
  }
  return next;
}

export const foldSteps = (steps: TimelineStep[]) => steps.reduce(applyStep, IDLE);

/**
 * When to show each step of a replay. Real gaps are kept in proportion, but
 * microsecond steps get a minimum so they can be seen, and timeouts a maximum.
 */
export function replaySchedule(steps: TimelineStep[], slowdown = 4, min = 130, max = 1600): number[] {
  let at = 0;
  return steps.map((s, i) => {
    if (i > 0) at += Math.min(max, Math.max(min, (s.t - steps[i - 1]!.t) * slowdown));
    return at;
  });
}
