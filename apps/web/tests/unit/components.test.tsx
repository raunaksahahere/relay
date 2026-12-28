import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DataTable } from "@/components/data-table";
import { Field, Loaded } from "@/components/common";
import { SignInForm } from "@/features/auth";
import { ApiError, api, setCsrfToken } from "@/lib/api";
import { ImageInput, useImages } from "@/components/image-input";
import { sendChat, sendResponse } from "@/lib/stream";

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

describe("Responses stream", () => {
  const sse = (events: object[]) => new Response(events.map((e) => `event: ${(e as { type: string }).type}\ndata: ${JSON.stringify(e)}\n\n`).join(""), { headers: { "x-relay-request-id": "r1", "x-relay-upstream-api": "chat" } });
  const send = () => sendResponse("/x", { stream: true }, new AbortController().signal, () => {});
  const delta = { type: "response.output_text.delta", delta: "Hi" };
  it("takes the result from the final event", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(sse([delta, { type: "response.completed", response: { status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "Hi" }] }], usage: { input_tokens: 1, output_tokens: 9, total_tokens: 10, output_tokens_details: { reasoning_tokens: 8 } } } }])));
    expect(await send()).toMatchObject({ text: "Hi", requestId: "r1", upstreamApi: "chat", usage: { completion_tokens: 9, reasoning_tokens: 8 }, output: [{ type: "message" }] });
  });
  it("does not pass off a cut stream as complete", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(sse([delta])));
    const out = await send();
    expect(out.text).toBe("Hi");
    expect(out.error?.message).toContain("before the answer was complete");
    expect(out.output).toBeUndefined();
  });
});

describe("image input", () => {
  function Host({ reason }: { reason?: string }) { return <ImageInput state={useImages()} reason={reason} />; }
  class Picture { onload?: () => void; onerror?: () => void; naturalWidth = 20; naturalHeight = 10; set src(url: string) { setTimeout(() => (url.length > 30 ? this.onload : this.onerror)?.()); } }
  const file = (name: string, type = "image/png", body = "pixels of a picture") => new File([body], name, { type });
  it("previews, replaces and removes without sending anything", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("Image", Picture);
    render(<Host />);
    const user = userEvent.setup();
    await user.upload(screen.getByTestId("image-file"), [file("a.png"), file("b.png")]);
    expect(await screen.findByAltText("b.png")).toBeInTheDocument();
    expect(screen.getByText(/2 of 10/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Replace a.png" }));
    await user.upload(screen.getByTestId("image-file"), file("c.png"));
    expect(await screen.findByAltText("c.png")).toBeInTheDocument();
    expect(screen.queryByAltText("a.png")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Remove c.png" }));
    expect(screen.queryByAltText("c.png")).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
    expect(localStorage).toHaveLength(0);
  });
  it("keeps what is attached when another file is bad", async () => {
    vi.stubGlobal("Image", Picture);
    render(<Host />);
    const input = screen.getByTestId("image-file");
    await userEvent.upload(input, file("a.png"));
    await screen.findByAltText("a.png");
    await userEvent.upload(input, file("broken.png", "image/png", "x"));
    expect(await screen.findByRole("alert")).toHaveTextContent("broken.png is damaged");
    expect(screen.getByAltText("a.png")).toBeInTheDocument();
  });
  it("says why it is off", () => {
    render(<Host reason="This model does not take images" />);
    expect(screen.getByRole("button", { name: "Add images" })).toBeDisabled();
    expect(screen.getByText("This model does not take images")).toBeInTheDocument();
  });
});
