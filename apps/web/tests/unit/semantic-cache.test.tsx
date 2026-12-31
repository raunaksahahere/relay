import { readFileSync } from "node:fs";

import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { CacheItem, type Item } from "@/features/semantic-cache";
import { SEMANTIC_REASONS, semanticText } from "@/lib/semantic";

const mutation = () => ({ mutate: vi.fn(), isPending: false });
vi.mock("@/hooks/use-session", () => ({ useTeam: vi.fn(), useTeamQuery: vi.fn(), useTeamMutation: () => mutation() }));

const item: Item = {
  id: "c", alias: "relay/faq", mode: "observe", embedding_model_id: "m", embedding_model: "openai-sim/sim-embed-words", scope: "key", threshold: 0.95, margin: 0.02, ttl_seconds: 3600,
  max_entries: 1000, deadline_ms: 500, same_subject: true, protected_terms: [], confirmed_at: null, entries: 3,
  statistics: { asked: 20, lookups: 18, results: { miss: 14, would_hit: 4, bypass: 2 }, reasons: [{ result: "miss", reason: "below_threshold", requests: 14 }], saved_micro: 0, would_have_saved_micro: 4000, lookup_micro: 1800, unknown_lookup_micro: 0, net_micro: -1800 },
  evidence: { since: "2026-12-30T00:00:00Z", lookups: 18, matches: 4, same_words: 3, different_words: 1, lowest_similarity: 0.96, enough: false, needed: 100 },
};

describe("the semantic cache", () => {
  it("shows a loss as a loss, and the evidence before it serves", async () => {
    render(<CacheItem item={item} days={30} manage onEdit={vi.fn()} />);
    expect(screen.getByText("-$0.0018")).toHaveClass("text-destructive");
    expect(screen.getByText(/worth \$0.004/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Serve answers" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("too few to conclude anything");
    expect(dialog).toHaveTextContent("Whether the matches were right is not measured");
  });

  it("offers nothing to those who may not change it", () => {
    render(<CacheItem item={item} days={30} manage={false} onEdit={vi.fn()} />);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("has words for every reason the gateway gives", () => {
    const source = ["semantic.rs", "pipeline/similar.rs"].map((f) => readFileSync(`../gateway/src/${f}`, "utf8")).join("\n");
    const given = [...source.matchAll(/(?:Err|ok_or|Some|reason:|skipped",|bypass",|else \{|==|!=)\s*\(?\s*"([a-z]+(?:_[a-z]+)+)"/g)].map((m) => m[1]!);
    expect(given.length).toBeGreaterThan(20);
    expect(given.filter((r) => !(r in SEMANTIC_REASONS) && r !== "would_hit")).toEqual([]);
    expect(semanticText({ result: "abstain", reason: "ambiguous", similarity: 0.98, saved_micro: 0, same_words: null })).toBe("Declined: similar questions had different answers, similarity 0.980");
  });
});
