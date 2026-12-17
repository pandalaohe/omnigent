import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { PendingBlindSecretCard } from "./BlindSecretCard";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/lib/uiLanguage", () => ({ uiLanguage: "en" }));

const fetchApi = vi.mocked(authenticatedFetch);
const path = "/v1/sessions/chat-example/blind-secrets";
const pendingPath = `${path}/pending`;
const answerPath = `${path}/request-example/answer`;
const searchPath = `${path}/request-example/search`;

function pending() {
  return Response.json({
    request: {
      id: "request-example",
      title: "Enter an MCP credential",
      destination: "Example MCP service",
      expires_at: Math.floor(Date.now() / 1000) + 120,
    },
  });
}

describe("PendingBlindSecretCard", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    fetchApi.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("debounces title search and sends exactly one selection from its result button", async () => {
    let answered = false;
    fetchApi.mockImplementation(async (url) => {
      if (url === pendingPath) return answered ? Response.json({ request: null }) : pending();
      if (url === searchPath) {
        return Response.json({
          items: [{ kind: "vault", title: "Deployment key", handle: "fake-opaque-handle" }],
        });
      }
      if (url === answerPath) {
        answered = true;
        return Response.json({ status: "saved" });
      }
      throw new Error("Unexpected fake API request");
    });

    render(<PendingBlindSecretCard sessionId="chat-example" working={false} />);
    await act(async () => {});
    const search = screen.getByRole("searchbox", { name: "Search secret titles" });
    const manual = screen.getByLabelText("Paste a key");
    expect(manual).toHaveAttribute("type", "password");
    fireEvent.change(search, { target: { value: "d" } });
    fireEvent.change(search, { target: { value: "de" } });
    fireEvent.change(search, { target: { value: "deployment" } });
    expect(fetchApi.mock.calls.map(([url]) => url)).toEqual([pendingPath]);
    await act(async () => vi.advanceTimersByTimeAsync(300));
    expect(fetchApi).toHaveBeenNthCalledWith(
      2,
      searchPath,
      expect.objectContaining({ method: "POST", body: '{"query":"deployment"}' }),
    );

    fireEvent.change(manual, { target: { value: "test-only-unused" } });
    const result = screen.getByRole("button", { name: /^Deployment key\s*Vault$/ });
    expect(result).toHaveClass("w-full", "whitespace-normal");
    fireEvent.click(result);
    fireEvent.click(result);
    expect(manual).toHaveValue("");
    await act(async () => {});
    expect(fetchApi.mock.calls.filter(([url]) => url === answerPath)).toEqual([
      [
        answerPath,
        expect.objectContaining({
          method: "POST",
          redirect: "error",
          body: '{"selection":"fake-opaque-handle"}',
        }),
      ],
    ]);
    expect(fetchApi.mock.calls.filter(([url]) => url === pendingPath)).toHaveLength(2);
    expect(screen.getByRole("status")).toHaveTextContent("Credential saved.");
  });

  it("clears masked manual input before the API settles and uses only fixed error copy", async () => {
    let rejectAnswer!: (response: Response) => void;
    fetchApi.mockImplementation(async (url) =>
      url === pendingPath
        ? pending()
        : new Promise<Response>((resolve) => {
            rejectAnswer = resolve;
          }),
    );

    render(<PendingBlindSecretCard sessionId="chat-example" working={false} />);
    await act(async () => {});
    const manual = screen.getByLabelText("Paste a key");
    expect(manual).toHaveAttribute("type", "password");
    expect(manual).toHaveAttribute("autocomplete", "off");
    expect(screen.queryByRole("button", { name: /reveal|show password/i })).toBeNull();
    fireEvent.change(manual, { target: { value: "manual-test-only" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(manual).toHaveValue("");
    expect(fetchApi).toHaveBeenLastCalledWith(
      answerPath,
      expect.objectContaining({ method: "POST", body: '{"value":"manual-test-only"}' }),
    );
    await act(async () => {
      rejectAnswer(
        Response.json({ error: "rate_limited", detail: "fake-server-detail" }, { status: 429 }),
      );
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Too many requests. Try again shortly.");
    expect(screen.queryByText("fake-server-detail")).toBeNull();
    expect(manual).toHaveValue("");
  });

  it("discards an old search response even when the transport resolves after cancellation", async () => {
    let finishOldSearch!: (response: Response) => void;
    let oldSignal: AbortSignal | null | undefined;
    fetchApi.mockImplementation(async (url, options) => {
      if (url === pendingPath) return pending();
      if (options?.body === '{"query":"old"}') {
        oldSignal = options.signal;
        return new Promise<Response>((resolve) => {
          finishOldSearch = resolve;
        });
      }
      return Response.json({
        items: [{ kind: "vault", title: "Current entry", handle: "current-handle" }],
      });
    });

    render(<PendingBlindSecretCard sessionId="chat-example" working={false} />);
    await act(async () => {});
    const search = screen.getByRole("searchbox", { name: "Search secret titles" });
    fireEvent.change(search, { target: { value: "old" } });
    await act(async () => vi.advanceTimersByTimeAsync(300));
    fireEvent.change(search, { target: { value: "current" } });
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => vi.advanceTimersByTimeAsync(300));
    expect(screen.getByRole("button", { name: /^Current entry\s*Vault$/ })).toBeVisible();

    await act(async () => {
      finishOldSearch(
        Response.json({
          items: [{ kind: "vault", title: "Old entry", handle: "old-handle" }],
        }),
      );
    });
    expect(screen.queryByRole("button", { name: /^Old entry\s*Vault$/ })).toBeNull();
    expect(screen.getByRole("button", { name: /^Current entry\s*Vault$/ })).toBeVisible();
  });

  it("reads idle sessions once, polls while working and stops on idle", async () => {
    fetchApi.mockImplementation(async () => Response.json({ request: null }));
    const view = render(<PendingBlindSecretCard sessionId="chat-example" working={false} />);
    await act(async () => vi.advanceTimersByTimeAsync(4000));
    expect(fetchApi).toHaveBeenCalledTimes(1);
    view.rerender(<PendingBlindSecretCard sessionId="chat-example" working />);
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(fetchApi).toHaveBeenCalledTimes(3);
    view.rerender(<PendingBlindSecretCard sessionId="chat-example" working={false} />);
    await act(async () => vi.advanceTimersByTimeAsync(4000));
    expect(fetchApi).toHaveBeenCalledTimes(3);
  });
});
