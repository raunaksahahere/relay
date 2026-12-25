import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DataTable } from "@/components/data-table";
import { Field, Loaded } from "@/components/common";
import { SignInForm } from "@/features/auth";
import { ApiError, api, setCsrfToken } from "@/lib/api";
import { sendChat } from "@/lib/stream";

const replace = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace }), useSearchParams: () => new URLSearchParams("next=/app/keys") }));
const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
afterEach(() => vi.unstubAllGlobals());

describe("api client", () => {
  it("sends the CSRF token with writes only", async () => {
    const fetch = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => reply({}));
    vi.stubGlobal("fetch", fetch);
    setCsrfToken("t0ken");
    await api("/a");
    await api("/a", { method: "POST", body: {} });
    expect(fetch.mock.calls[0]![1].headers).not.toHaveProperty("X-CSRF-Token");
    expect(fetch.mock.calls[1]![1].headers).toHaveProperty("X-CSRF-Token", "t0ken");
  });
  it("keeps the server's code and message", async () => {
    vi.stubGlobal("fetch", async () => reply({ error: { code: "budget_exceeded", message: "No money" } }, 402));
    await expect(api("/a")).rejects.toMatchObject({ status: 402, code: "budget_exceeded", message: "No money" } satisfies Partial<ApiError>);
  });
});

describe("streamed chat", () => {
  const stream = (text: string) => vi.stubGlobal("fetch", async () => new Response(text, { headers: { "x-relay-request-id": "r1" } }));
  const run = () => sendChat("/x", { stream: true }, new AbortController().signal, () => {});
  it("collects text, usage and metadata", async () => {
    stream('data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2},"relay":{"provider":"p"}}\n\ndata: [DONE]\n\n');
    expect(await run()).toMatchObject({ text: "Hi", requestId: "r1", usage: { total_tokens: 2 }, meta: { provider: "p" } });
  });
  it("does not pass off a cut stream as complete", async () => {
    stream('data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n');
    expect((await run()).error?.message).toMatch(/before the answer was complete/);
  });
});

describe("components", () => {
  it("links a field's error to its input", () => {
    render(<Field label="Name" error="Required">{(p) => <input {...p} />}</Field>);
    expect(screen.getByLabelText("Name")).toHaveAccessibleDescription("Required");
    expect(screen.getByLabelText("Name")).toBeInvalid();
  });
  it("offers a retry when loading fails", async () => {
    const refetch = vi.fn();
    render(<Loaded query={{ data: undefined, error: new Error("Down"), isPending: false, refetch }}>{() => null}</Loaded>);
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });
  it("sorts and opens rows from the keyboard", async () => {
    const open = vi.fn();
    render(<DataTable columns={[{ accessorKey: "n", header: "N" }]} rows={[{ n: 2 }, { n: 1 }]} rowId={(r) => String(r.n)} onRowClick={open} rowLabel={(r) => `row ${r.n}`} />);
    await userEvent.click(screen.getByRole("button", { name: "N" }));
    await userEvent.click(screen.getByRole("button", { name: "N" }));
    expect(screen.getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["1", "2"]);
    screen.getByRole("row", { name: "row 1" }).focus();
    await userEvent.keyboard("{Enter}");
    expect(open).toHaveBeenCalledWith({ n: 1 });
  });
});

it("signs in and returns to the page that asked for it", async () => {
  vi.stubGlobal("fetch", async (url: string) => (url === "/api/config" ? reply({ demo_mode: false }) : reply({ csrf_token: "c" })));
  render(<QueryClientProvider client={new QueryClient()}><SignInForm /></QueryClientProvider>);
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByText("Enter a valid email address")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Email"), "a@example.com");
  await userEvent.type(screen.getByLabelText("Password"), "secret");
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
  await waitFor(() => expect(replace).toHaveBeenCalledWith("/app/keys"));
});
