import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { type Report, ReportView } from "@/features/simulations";

const side = { routable: 200, choices: [], top_deployment: { deployment: "openai", share: 1 }, with_fallback: 0, fallback_share: 0, missing_price_share: 0, exclusions: [] };
const report: Report = {
  cohort: { population: 200, sampled: 200, replayed: 200, excluded: [], coverage: 1 }, confidence: "normal", unknown: [],
  observed: { cost_micro: 9_000_000, successful: 200, fallbacks: 0 }, agreement: { compared: 200, same: 190, share: 0.95 },
  routable: { both: 200, only_baseline: 0, only_candidate: 0, neither: 0 }, lost: { requests: 0, share: 0, observed_micro: 0, reasons: [] },
  cost: { matched: 200, without_tokens: 0, bounded: 0, baseline_micro: 8_000_000, candidate_micro: 6_000_000, delta_micro: -2_000_000, delta_share: -0.25, window_delta_micro: -2_000_000, window_interval_micro: null },
  sensitivity: [{ output_percent: 80, baseline_micro: 8_000_000, candidate_micro: 5_000_000, delta_micro: -3_000_000, delta_share: -0.375 }],
  changed: { requests: 50, share: 0.25, moves: [{ from: "openai/a", to: "local/b", requests: 50, delta_micro: -2_000_000 }] },
  baseline: side, candidate: side, latency: null, budget: null, assumptions: ["Nothing is said about the quality of answers."],
};

describe("a simulation", () => {
  it("shows the difference, what it rests on and what it does not say", () => {
    render(<ReportView r={report} onShow={vi.fn()} />);
    expect(screen.getByText("-25.0%")).toBeInTheDocument();
    expect(screen.getByText("$8.00 to $6.00 for the 200 requests that both serve, with the tokens they really had")).toBeInTheDocument();
    expect(screen.getByText("Scenario: other models write 20% less")).toBeInTheDocument();
    expect(screen.getByText("Too few measurements")).toBeInTheDocument();
    expect(screen.getByText("95.0%")).toBeInTheDocument();
    expect(screen.getByText(/about the quality of answers/)).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("says when neither policy serves a request", () => {
    render(<ReportView onShow={vi.fn()} r={{ ...report, routable: { ...report.routable, both: 197, neither: 3 } }} />);
    expect(screen.getByText("3 requests would be served by neither policy")).toBeInTheDocument();
    expect(screen.queryByText("Every request that is served now would still be")).not.toBeInTheDocument();
  });

  it("does not present refused requests as money saved", async () => {
    const show = vi.fn();
    render(<ReportView onShow={show} r={{ ...report, confidence: "insufficient", cohort: { ...report.cohort, sampled: 12, replayed: 10, excluded: [{ reason: "not_permitted_now", requests: 2 }] },
      lost: { requests: 10, share: 1, observed_micro: 5, reasons: [{ code: "no_tools", requests: 10, capability: true }] },
      candidate: { ...side, exclusions: [{ model: "local/b", code: "no_tools", requests: 10, capability: true }] },
      changed: { requests: 10, share: 1, moves: [{ from: "openai/a", to: null, requests: 10, delta_micro: null }] },
      cost: { ...report.cost, matched: 0, baseline_micro: null, candidate_micro: null, delta_micro: null, delta_share: null, window_delta_micro: null } }} />);
    expect(screen.getByText("Nothing to compare")).toBeInTheDocument();
    expect(screen.getByText("100% of the requests. Not counted as a saving")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("too few to conclude anything");
    expect(screen.getByText("The API key may no longer use this alias")).toBeInTheDocument();
    expect(within(screen.getByText("local/b").closest("li")!).getByText("Cannot do it")).toBeInTheDocument();
    await userEvent.click(screen.getAllByRole("button", { name: "Show them" })[0]!);
    expect(show).toHaveBeenCalledWith("lost");
  });

  it("gives the interval of a sample, and none for turns", () => {
    render(<ReportView onShow={vi.fn()} r={{ ...report, agreement: null, cohort: { ...report.cohort, population: 900 }, cost: { ...report.cost, window_delta_micro: -9_000_000, window_interval_micro: [-10_000_000, 1_000_000] } }} />);
    expect(screen.getByText(/95% interval of the sampling alone: -\$10.00 to \+\$1.00/)).toBeInTheDocument();
    expect(screen.getByText(/turns depend on what came before/)).toBeInTheDocument();
  });
});
