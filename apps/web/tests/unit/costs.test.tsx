import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ChangeCard, fixed, ForecastCard, type Parts, Recommendations, Waiting } from "@/features/costs";

vi.mock("next/navigation", () => ({ useRouter: () => ({}), useSearchParams: () => new URLSearchParams(), usePathname: () => "/" }));
const history = { first_day: "2026-01-01", days: 9, active_days: 9, total_micro: 9_000_000, largest_day_micro: 2_000_000, unknown_micro: 0, estimated_micro: 0 };
const none: Parts = { volume: 0, models: 0, input: 0, output: 0, prices: 0, repeats: 0, other: 0 };

describe("costs", () => {
  it("asks about one period in the whole view", () => {
    const q = new URLSearchParams(fixed("range=24h", Date.UTC(2026, 0, 2)));
    expect([q.get("range"), q.get("start"), q.get("end")]).toEqual(["custom", "2026-01-01T00:00:00.000Z", "2026-01-02T00:00:00.000Z"]);
    expect(fixed("range=custom&start=a&end=b")).toBe("range=custom&start=a&end=b");
  });

  it("explains a long wait", () => {
    vi.useFakeTimers();
    render(<Waiting />);
    expect(screen.queryByText(/shorter period/)).not.toBeInTheDocument();
    act(() => vi.advanceTimersByTime(4000));
    expect(screen.getByText(/shorter period is faster/)).toBeInTheDocument();
    vi.useRealTimers();
  });

  it("says when there is nothing to compare with", () => {
    render(<ChangeCard c={{ previous_micro: 0, current_micro: 5, change_micro: 5, parts: null, models_without_price: [] }} />);
    expect(screen.getByText(/everything is new/)).toBeInTheDocument();
  });

  it("shows each cause with its sign", () => {
    render(<ChangeCard c={{ previous_micro: 3_000_000, current_micro: 4_000_000, change_micro: 1_000_000, parts: { ...none, volume: 1_500_000, prices: -500_000 }, models_without_price: ["a/b"] }} />);
    expect(screen.getByText("+$1.50")).toBeInTheDocument();
    expect(screen.getByText("-$0.50")).toBeInTheDocument();
    expect(screen.getByText(/Prices of a\/b are gone/)).toBeInTheDocument();
  });

  it("does not guess without history", () => {
    render(<ForecastCard f={{ history: { ...history, days: 1, active_days: 1, total_micro: 3_000_000, largest_day_micro: 3_000_000 }, as_of: "", days: [], daily_micro: null, budgets: [], month: { state: "insufficient_history", reason: "few_days", message: "Insufficient spending history for a reliable forecast.", spent_micro: 5, complete_days: 1, least_days: 14 }, anomalies: { state: "insufficient_history", least_days: 14, days: [] } }} />);
    expect(screen.getByText(/needs 14 complete days since the first charge. There is 1/)).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Insufficient spending history for a reliable forecast.");
    expect(screen.getByText("$3.00, on 1 day with charges")).toBeInTheDocument();
    expect(screen.queryByText(/Month end|Range/)).not.toBeInTheDocument();
  });

  it("calls a range of a few days a scenario", () => {
    const month = { state: "estimate", spent_micro: 5, complete_days: 9, least_days: 14, expected_micro: 9, low_micro: 8, high_micro: 10, range_basis: "recent_days", method: "last_week", backtest: { trials: 2, days_ahead: 3, error: 0.3, bias: 0, total_error: 0.2, miss_micro: 2_000_000 } } as const;
    render(<ForecastCard f={{ history, as_of: "", days: [], daily_micro: 1, budgets: [], month, anomalies: { state: "ok", least_days: 14, days: [] } }} />);
    expect(screen.getByText(/not a probability.*off by 20.0%, or \$2.00/)).toBeInTheDocument();
  });

  it("warns about overlaps, and never adds amounts up", async () => {
    const open = vi.fn();
    const base = { alternative: null, requests: 3, evidence: { part: "failed" }, simulate: null };
    render(<Recommendations open={open} items={[
      { ...base, rank: 1, kind: "failed_attempts", scope: { model: "p/m" }, benefit_micro: 2_000_000, basis: "observed", enough: false, notes: ["most_it_can_save"], overlaps_with: [2] },
      { ...base, rank: 2, kind: "cheaper_model", scope: { alias: "relay/auto", model: "p/m" }, alternative: "q/n", benefit_micro: 1_000_000, basis: "modeled", enough: true, notes: ["quality_not_compared"], overlaps_with: [1], simulate: { alias: "relay/auto", strategy: "lowest_cost" } },
    ]} />);
    const [first, second] = screen.getAllByRole("listitem") as [HTMLElement, HTMLElement];
    expect(within(first).getByText(/same charges as no. 2/)).toBeInTheDocument();
    expect(within(first).getByText(/too few to rely on/)).toBeInTheDocument();
    expect(within(second).getByRole("link", { name: "Simulate" })).toHaveAttribute("href", "/app/routing?simulate=relay%2Fauto&strategy=lowest_cost");
    expect(screen.queryByText(/\$3\.00/)).not.toBeInTheDocument();
    await userEvent.click(within(first).getByRole("button"));
    expect(open).toHaveBeenCalledWith(expect.objectContaining({ query: { part: "failed" } }));
  });
});
