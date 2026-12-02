import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useLinkedTerminals } from "./useLinkedTerminals";
import { usePullRequestReviewThreads } from "./usePullRequestReviewThreads";
import {
  useWorkspaceDirectory,
  useWorkspaceFileExists,
  useWorkspaceFileSearch,
} from "./useWorkspaceChangedFiles";
import { useWorkspaceFileIndex } from "./useWorkspaceFileIndex";
import { useWorktreeStatus } from "./useWorktreeStatus";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import {
  clearAuthPollingPaused,
  isAuthPollingPaused,
  pauseAuthPolling,
  subscribeAuthPollingPaused,
} from "@/lib/authPollingGate";
import type { ServerInfo } from "@/lib/capabilities";
import { setOmnigentHostConfig } from "@/lib/host";
import { authenticatedFetch, resolveIdentity } from "@/lib/identity";

const SERVER_INFO = {
  version: "0.24.0",
  accounts: false,
  worktree_status: true,
} as unknown as ServerInfo;

const CLEAN_WORKTREE_PAYLOAD = {
  own: {
    state: "clean",
    reason: null,
    path: "/opt/work/repo",
    branch: "main",
    merged: true,
    merge_target: "main",
    files: [],
  },
  aggregate: { state: "clean", reason: null },
  blockers: [],
  session_count: 1,
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <CapabilitiesProvider info={SERVER_INFO}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </CapabilitiesProvider>
  );
  return { client, wrapper };
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

describe("UI polling guards (temp sessions, 404/409 backoff, server-keyed 401 pause)", () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    setOmnigentHostConfig({ serverIdentity: "server-a" });
    clearAuthPollingPaused();
    fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse({}));
  });

  afterEach(() => {
    clearAuthPollingPaused();
    setOmnigentHostConfig({});
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("permanently suppresses fetches for temp:* session ids across scoped hooks", () => {
    const { wrapper } = makeWrapper();
    const tempId = "temp:deadbeef01234567";

    renderHook(() => useWorktreeStatus(tempId), { wrapper });
    renderHook(() => useLinkedTerminals(tempId), { wrapper });
    renderHook(
      () =>
        usePullRequestReviewThreads(tempId, "https://github.com/org/repo/pull/1", null, "r1", true),
      { wrapper },
    );
    renderHook(() => useWorkspaceFileIndex(tempId, "app", { enabled: true }), { wrapper });
    renderHook(() => useWorkspaceFileSearch(tempId, "app"), { wrapper });
    renderHook(() => useWorkspaceFileExists(tempId, "src/index.ts"), { wrapper });
    renderHook(() => useWorkspaceDirectory(tempId, "src"), { wrapper });

    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("slows worktree-status polling to 60 s after 404/409 and recovers when 200 returns", async () => {
    vi.useFakeTimers();
    fetchSpy
      .mockResolvedValueOnce(jsonResponse({ detail: "not found" }, 404))
      .mockResolvedValue(jsonResponse(CLEAN_WORKTREE_PAYLOAD, 200));
    const { wrapper } = makeWrapper();

    const { result } = renderHook(() => useWorktreeStatus("conv-recover"), { wrapper });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // At 30 s (past the normal 25 s interval), 404 backoff must NOT have retried yet.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // At 60 s, the slow backoff retries and recovers with live worktree data.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(31_000);
      await flushMicrotasks();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(result.current.data?.own.state).toBe("clean");

    // Once healthy again, normal 25 s polling resumes.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_100);
      await flushMicrotasks();
    });
    expect(fetchSpy.mock.calls.length).toBeGreaterThanOrEqual(3);
  });

  it("keeps useLinkedTerminals enabled without a workspace gate and backs off to 60 s on 409", async () => {
    vi.useFakeTimers();
    fetchSpy.mockResolvedValueOnce(jsonResponse({ detail: "host offline" }, 409)).mockResolvedValue(
      jsonResponse(
        {
          terminals: [
            {
              terminal_id: "0123456789abcdef0123456789abcdef",
              host_id: "host-remote",
              host_name: "remote",
              elevated: false,
              instance_id: "inst-1",
              agent_tier: "read",
            },
          ],
          complete: true,
        },
        200,
      ),
    );
    const { wrapper } = makeWrapper();

    const { result } = renderHook(() => useLinkedTerminals("conv-other-host"), { wrapper });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // At 20 s (past normal 15 s interval), 409 backoff has not fired yet.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // At 60 s, slow recovery polls again and delivers linked terminals from the other host.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(41_000);
      await flushMicrotasks();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(result.current.data).toHaveLength(1);
    expect(result.current.data?.[0]?.hostId).toBe("host-remote");
  });

  it("pauses on 401, ignores public 200s, recovers via bounded /v1/me probe, and invalidates cached 401 worktree status once", async () => {
    vi.useFakeTimers();
    let worktreeCalls = 0;
    let meCalls = 0;
    let meAuthed = true;

    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("/v1/me")) {
        meCalls += 1;
        return Promise.resolve(
          meAuthed
            ? jsonResponse({ user_id: "alice", is_admin: false }, 200)
            : jsonResponse({ detail: "unauthorized" }, 401),
        );
      }
      if (url.includes("/health") || url.includes("/v1/info")) {
        return Promise.resolve(jsonResponse({ ok: true }, 200));
      }
      if (url.includes("/worktree-status")) {
        worktreeCalls += 1;
        return Promise.resolve(
          meAuthed
            ? jsonResponse(CLEAN_WORKTREE_PAYLOAD, 200)
            : jsonResponse({ detail: "unauthorized" }, 401),
        );
      }
      return Promise.resolve(jsonResponse({}, 200));
    });

    // Warm the cached resolveIdentity() first to prove recovery works even when identity was cached.
    await act(async () => {
      await resolveIdentity();
    });
    expect(meCalls).toBe(1);

    // Session expires: worktree-status gets 401 and pauses polling.
    meAuthed = false;
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useWorktreeStatus("conv-auth-recover"), { wrapper });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(worktreeCalls).toBe(1);
    expect(isAuthPollingPaused()).toBe(true);

    // Public 200 responses (/health, /v1/info) and /auth/ 401 must NOT clear or alter the pause.
    await authenticatedFetch("/health");
    await authenticatedFetch("/v1/info");
    expect(isAuthPollingPaused()).toBe(true);

    // First recovery probe fires at 5 s (still 401) -> stays paused, backs off to 10 s.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
    });
    expect(meCalls).toBe(2);
    expect(worktreeCalls).toBe(1);
    expect(isAuthPollingPaused()).toBe(true);

    // At +5 s more (10 s total after first failure = not yet at 10 s backoff), no second probe yet.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
    });
    expect(meCalls).toBe(2);

    // Auth recovers before the 10 s probe fires -> /v1/me 200 clears pause and invalidates worktree status once.
    meAuthed = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
      await flushMicrotasks();
    });
    expect(meCalls).toBe(3);
    expect(isAuthPollingPaused()).toBe(false);
    expect(worktreeCalls).toBe(2);
    expect(result.current.data?.own.state).toBe("clean");

    // Negative check: /auth/ wrong-password 401 must not pause polling.
    fetchSpy.mockResolvedValueOnce(jsonResponse({ error: "bad password" }, 401));
    await authenticatedFetch("/auth/users/me/password", { method: "POST" });
    expect(isAuthPollingPaused()).toBe(false);
  });

  it("keys 401 pause to the active server connection, drops it on switch, and ignores late old-server probes", async () => {
    vi.useFakeTimers();
    let resolveOldProbe!: (res: Response) => void;
    const oldProbePromise = new Promise<Response>((resolve) => {
      resolveOldProbe = resolve;
    });

    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("/v1/me")) return oldProbePromise;
      return Promise.resolve(jsonResponse({ detail: "unauthorized" }, 401));
    });

    const unsub = subscribeAuthPollingPaused(() => {});
    try {
      // Server A pauses and starts an in-flight /v1/me recovery probe at 5 s.
      await authenticatedFetch("/v1/sessions");
      expect(isAuthPollingPaused()).toBe(true);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
        await flushMicrotasks();
      });

      // Switch to Server B: Server A's pause is dropped immediately.
      setOmnigentHostConfig({ serverIdentity: "server-b" });
      expect(isAuthPollingPaused()).toBe(false);

      // Server B gets its own 401 pause.
      pauseAuthPolling("server-b");
      expect(isAuthPollingPaused()).toBe(true);

      // Server A's late 200 /v1/me completion must NOT clear Server B's pause.
      resolveOldProbe(jsonResponse({ user_id: "alice", is_admin: false }, 200));
      await act(async () => {
        await flushMicrotasks();
      });
      expect(isAuthPollingPaused()).toBe(true);
    } finally {
      unsub();
    }
  });
});
