import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";

import { rangeOf } from "@/hooks/use-range";
import { TeamProvider, useTeam } from "@/hooks/use-session";
import { date } from "@/lib/format";
import type { Me } from "@/types/api";

function Page() {
  const { team, switchTeam } = useTeam();
  const [draft, setDraft] = useState("");
  return (
    <>
      <input aria-label="Draft" value={draft} onChange={(e) => setDraft(e.target.value)} />
      <button type="button" onClick={() => switchTeam(team.id === "a" ? "b" : "a")}>Switch</button>
      <p>Team {team.id}</p>
    </>
  );
}

describe("the dashboard", () => {
  it("does not carry a draft into another team, even one it already knows", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
    for (const id of ["a", "b"]) client.setQueryData(["team", id, ""], { id, permissions: [] });
    const me = { teams: [{ id: "a" }, { id: "b" }] } as unknown as Me;
    render(<QueryClientProvider client={client}><TeamProvider me={me} fallback={() => null}><Page /></TeamProvider></QueryClientProvider>);
    await userEvent.type(screen.getByLabelText("Draft"), "for a only");
    await userEvent.click(screen.getByRole("button", { name: "Switch" }));
    expect(screen.getByText("Team b")).toBeInTheDocument();
    expect(screen.getByLabelText("Draft")).toHaveValue("");
  });

  it("ignores a range it does not know", () => {
    expect(rangeOf("90d", "7d")).toBe("7d");
    expect(rangeOf("custom", "7d")).toBe("custom");
    expect(rangeOf(null, "24h")).toBe("24h");
  });

  it("keeps a UTC day on its own date", () => {
    expect(date("2026-01-01")).toBe("01 Jan 2026");
  });
});
