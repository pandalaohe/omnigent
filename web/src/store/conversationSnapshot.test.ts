import { onlineManager, QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sessionQueryOptions, trackRefreshedSessionRead } from "@/hooks/useSession";
import type * as SessionsApi from "@/lib/sessionsApi";
import { fetchSessionItemsPage, getSessionSlim, INITIAL_WINDOW_ITEMS } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { fetchConversationSnapshot, type SnapshotReadPolicy } from "./conversationSnapshot";

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  getSessionSlim: vi.fn(),
  fetchSessionItemsPage: vi.fn(),
}));

const getSession = vi.mocked(getSessionSlim);
const getPage = vi.mocked(fetchSessionItemsPage);
const session = (title: string) => ({ id: "conv-1", title }) as unknown as Session;
const page = { items: [], hasMore: false };

function timeoutError(): DOMException {
  return new DOMException("session read timed out", "TimeoutError");
}

/** Retries any failure up to `attempts` times; times out the attempts listed in `timeOut`. */
function policy({ attempts = 3, timeOut = [] as number[] } = {}): SnapshotReadPolicy {
  return {
    async withRetries(read) {
      for (let attempt = 0; ; attempt++) {
        try {
          // eslint-disable-next-line no-await-in-loop
          return await read(attempt);
        } catch (error) {
          if (attempt + 1 >= attempts) throw error;
        }
      }
    },
    withDeadline(read, attempt) {
      const controller = new AbortController();
      const result = read(controller.signal);
      if (!timeOut.includes(attempt)) return result;
      result.catch(() => {});
      controller.abort(timeoutError());
      return Promise.reject(timeoutError());
    },
  };
}

describe("fetchConversationSnapshot", () => {
  let client: QueryClient;
  beforeEach(() => {
    client = new QueryClient();
    getPage.mockResolvedValue(page);
  });
  afterEach(() => {
    client.clear();
    vi.resetAllMocks();
  });

  it("reads a fresh session and the newest page, and caches the session", async () => {
    client.setQueryData(["session", "conv-1"], session("cached"));
    getSession.mockResolvedValue(session("fresh"));

    const snapshot = await fetchConversationSnapshot(client, "conv-1", policy());

    expect(snapshot).toEqual({ session: session("fresh"), page });
    expect(getSession).toHaveBeenCalledWith(
      "conv-1",
      expect.objectContaining({ refreshState: true }),
    );
    expect(getPage).toHaveBeenCalledWith(
      "conv-1",
      expect.objectContaining({ limit: INITIAL_WINDOW_ITEMS }),
    );
    expect(client.getQueryData(["session", "conv-1"])).toEqual(session("fresh"));
  });

  it("retries a failed read without repeating the other one", async () => {
    getSession.mockRejectedValueOnce(new Error("503")).mockResolvedValue(session("fresh"));

    await fetchConversationSnapshot(client, "conv-1", policy());

    expect(getSession).toHaveBeenCalledTimes(2);
    expect(getPage).toHaveBeenCalledTimes(1);
  });

  it("drops a session read it started when that read times out, so the retry reads afresh", async () => {
    const signals: AbortSignal[] = [];
    getSession.mockImplementation((_id, options) => {
      if (options?.signal) signals.push(options.signal);
      return signals.length === 1 ? new Promise(() => {}) : Promise.resolve(session("fresh"));
    });

    const snapshot = await fetchConversationSnapshot(client, "conv-1", policy({ timeOut: [0] }));

    expect(snapshot.session).toEqual(session("fresh"));
    expect(signals).toHaveLength(2);
    expect(signals[0]?.aborted).toBe(true);
  });

  it("reads directly after timing out on another caller's refreshed read, and leaves that read running", async () => {
    let otherCallerSignal: AbortSignal | undefined;
    // Another caller already has a refreshed session read in flight; it never answers.
    const otherCallersRead = client.fetchQuery({
      queryKey: ["session", "conv-1"],
      queryFn: ({ signal }) => {
        otherCallerSignal = signal;
        return trackRefreshedSessionRead(
          client,
          "conv-1",
          () => new Promise<Session>(() => {}),
          signal,
        );
      },
    });
    // Teardown cancels it; that rejection belongs to the other caller.
    otherCallersRead.catch(() => {});
    getSession.mockResolvedValue(session("direct"));

    const snapshot = await fetchConversationSnapshot(client, "conv-1", policy({ timeOut: [0] }));

    expect(snapshot.session).toEqual(session("direct"));
    expect(getSession).toHaveBeenCalledTimes(1);
    expect(client.getQueryData(["session", "conv-1"])).toEqual(session("direct"));
    expect(otherCallerSignal?.aborted).toBe(false);
  });

  it("does not join an in-flight metadata-only read and keeps the refreshed cache after metadata settles", async () => {
    let metadataSignal: AbortSignal | undefined;
    let resolveMetadata!: (value: Session) => void;
    const metadataRead = client.fetchQuery({
      queryKey: ["session", "conv-1"],
      queryFn: ({ signal }) => {
        metadataSignal = signal;
        return new Promise<Session>((resolve) => {
          resolveMetadata = resolve;
        });
      },
    });
    getSession.mockResolvedValue(session("refreshed"));

    const snapshot = await fetchConversationSnapshot(client, "conv-1", policy());

    expect(snapshot.session).toEqual(session("refreshed"));
    expect(getSession).toHaveBeenCalledWith(
      "conv-1",
      expect.objectContaining({ refreshState: true }),
    );
    expect(metadataSignal?.aborted).toBe(false);
    resolveMetadata(session("metadata-only"));
    await metadataRead;
    await Promise.resolve();
    // Late metadata completion must not clobber the newer refreshed snapshot in cache.
    expect(client.getQueryData(["session", "conv-1"])).toEqual(session("refreshed"));
  });

  it("does not join a metadata-only read started after a cancelled refreshed read", async () => {
    let cancelledSignal: AbortSignal | undefined;
    getSession.mockImplementationOnce((_id, options) => {
      cancelledSignal = options?.signal;
      // Intentionally ignore abort so the old HTTP promise stays pending after cancelQueries.
      return new Promise<Session>(() => {});
    });
    const cancelledRefresh = client.fetchQuery(sessionQueryOptions("conv-1"));
    cancelledRefresh.catch(() => {});
    await client.cancelQueries({ queryKey: ["session", "conv-1"], exact: true });
    expect(cancelledSignal?.aborted).toBe(true);

    let resolveMetadata!: (value: Session) => void;
    const metadataRead = client.fetchQuery({
      queryKey: ["session", "conv-1"],
      queryFn: () =>
        new Promise<Session>((resolve) => {
          resolveMetadata = resolve;
        }),
    });
    getSession.mockResolvedValueOnce(session("refreshed-after-cancel"));

    const snapshot = await fetchConversationSnapshot(client, "conv-1", policy());

    expect(snapshot.session).toEqual(session("refreshed-after-cancel"));
    expect(getSession).toHaveBeenCalledTimes(2);
    resolveMetadata(session("metadata-only"));
    await metadataRead;
    await Promise.resolve();
    expect(client.getQueryData(["session", "conv-1"])).toEqual(session("refreshed-after-cancel"));
  });

  it("does not cancel another caller's paused metadata-only query when bind times out", async () => {
    onlineManager.setOnline(false);
    try {
      const pausedRead = client.fetchQuery({
        queryKey: ["session", "conv-1"],
        queryFn: () => Promise.resolve(session("paused-metadata")),
        networkMode: "online",
      });
      pausedRead.catch(() => {});
      expect(client.getQueryState(["session", "conv-1"])?.fetchStatus).toBe("paused");

      getSession
        .mockImplementationOnce(() => new Promise<Session>(() => {}))
        .mockResolvedValueOnce(session("fresh-while-paused"));

      const snapshot = await fetchConversationSnapshot(client, "conv-1", policy({ timeOut: [0] }));

      expect(snapshot.session).toEqual(session("fresh-while-paused"));
      expect(client.getQueryState(["session", "conv-1"])?.fetchStatus).toBe("paused");
    } finally {
      onlineManager.setOnline(true);
    }
  });
});
