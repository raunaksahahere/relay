import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { TopologyView } from "@/components/topology";
import recording from "@/lib/recorded-traces.json";
import { foldSteps, replaySchedule } from "@/lib/topology";
import type { TimelineStep } from "@/types/api";

const trace = (id: string) => recording.traces.find((t) => t.id === id)!.steps as TimelineStep[];

describe("topology from recorded traces", () => {
  it("shows the failed primary and the provider that answered", () => {
    const t = foldSteps(trace("primary_timeout"));
    expect(t).toMatchObject({ ingress: "ok", routing: "ok", finished: true, providers: { "openai-sim": "failed", "anthropic-sim": "ok" } });
  });
  it("shows a provider with an open circuit as skipped, not failed", () => expect(foldSteps(trace("breaker_open")).providers["openai-sim"]).toBe("skipped"));
  it("leaves an interrupted stream failed, with no second provider", () => expect(foldSteps(trace("mid_stream")).providers).toEqual({ "openai-sim": "failed" }));
  it("starts over with each request", () => expect(foldSteps([...trace("primary_timeout"), trace("normal")[0]!]).providers).toEqual({}));
  it("stops at the gateway when a limit refuses", () => {
    const step = { t: 0, stage: "received", status: "ok", message: "" } as TimelineStep;
    expect(foldSteps([step, { ...step, stage: "rejected", status: "error" }])).toMatchObject({ ingress: "failed", routing: "idle", finished: true });
  });
});

it("replays in order, within bounds", () => {
  const steps = trace("primary_timeout");
  const at = replaySchedule(steps);
  expect(at[0]).toBe(0);
  at.slice(1).forEach((v, i) => { expect(v - at[i]!).toBeGreaterThanOrEqual(130); expect(v - at[i]!).toBeLessThanOrEqual(1600); });
});

it("describes the path in text for screen readers", () => {
  render(<TopologyView topology={foldSteps(trace("primary_500"))} providers={[{ slug: "openai-sim", name: "Primary", breaker: "open" }]} />);
  expect(screen.getByRole("img")).toHaveAccessibleName(/Primary: Failed, circuit open/);
});
