import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useBinaryFilePreview, useFileContent } from "./useFileContent";
import { useLinkedTerminals } from "./useLinkedTerminals";
import { usePullRequestReviewThreads } from "./usePullRequestReviewThreads";
import { useTerminals } from "./useTerminals";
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
import { authenticatedFetch, getCurrentUserId, resolveIdentity } from "@/lib/identity";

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

  it("slows worktree-status polling to 60 s after 404/409 without a workspace gate and recovers on 200", async () => {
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

  it("backs off swallowed 409 in useTerminals and swallowed 404 in useLinkedTerminals to 60 s", async () => {
    vi.useFakeTimers();
    let terminalCalls = 0;
    let linkedCalls = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("/resources/terminals")) {
        terminalCalls += 1;
        return Promise.resolve(jsonResponse({ detail: "runner disconnected" }, 409));
      }
      if (url.includes("/host-terminals")) {
        linkedCalls += 1;
        return Promise.resolve(jsonResponse({ detail: "not found" }, 404));
      }
      return Promise.resolve(jsonResponse({}, 200));
    });
    const { wrapper } = makeWrapper();

    renderHook(() => useTerminals("conv-swallowed-409", { reconcileWhilePending: true }), {
      wrapper,
    });
    renderHook(() => useLinkedTerminals("conv-swallowed-404"), { wrapper });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(terminalCalls).toBe(1);
    // useTerminals also mounts useLinkedTerminals for conv-swallowed-409, so two host-terminals reads fire.
    expect(linkedCalls).toBe(2);

    // Past normal fast intervals (3 s terminals reconcile, 15 s linked terminals), 60 s backoff holds.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
    });
    expect(terminalCalls).toBe(1);
    expect(linkedCalls).toBe(2);

    // At 60 s, slow recovery polls fire once more.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(31_000);
      await flushMicrotasks();
    });
    expect(terminalCalls).toBe(2);
    expect(linkedCalls).toBe(4);
  });

  it("backs off file-preview 404 and file-content 409 polling to 60 s", async () => {
    vi.useFakeTimers();
    let previewCalls = 0;
    let textCalls = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("diagram.svg")) {
        previewCalls += 1;
        if (previewCalls === 1) {
          return Promise.resolve(
            new Response("<svg xmlns='http://www.w3.org/2000/svg'/>", {
              status: 200,
              headers: { "Content-Type": "image/svg+xml" },
            }),
          );
        }
        return Promise.resolve(jsonResponse({ detail: "file removed" }, 404));
      }
      if (url.includes("notes.md")) {
        textCalls += 1;
        if (textCalls === 1) {
          return Promise.resolve(
            jsonResponse(
              {
                path: "notes.md",
                content: "hello",
                encoding: "utf-8",
                bytes: 5,
                truncated: false,
                content_type: "text/markdown",
              },
              200,
            ),
          );
        }
        return Promise.resolve(jsonResponse({ detail: "runner offline" }, 409));
      }
      return Promise.resolve(jsonResponse({}, 200));
    });
    const { wrapper } = makeWrapper();

    renderHook(() => useBinaryFilePreview("conv-file-404", "diagram.svg", { visible: true }), {
      wrapper,
    });
    renderHook(() => useFileContent("conv-file-409", "notes.md", { visible: true }), { wrapper });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(previewCalls).toBe(1);
    expect(textCalls).toBe(1);

    // First normal poll (5 s) gets 404 (preview) and 409 (text).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_500);
      await flushMicrotasks();
    });
    expect(previewCalls).toBe(2);
    expect(textCalls).toBe(2);

    // At +35 s (past the normal 30 s failing interval), 60 s backoff holds for both.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(35_000);
      await flushMicrotasks();
    });
    expect(previewCalls).toBe(2);
    expect(textCalls).toBe(2);

    // At +60 s total since the 404/409, slow backoff retries.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(26_000);
      await flushMicrotasks();
    });
    expect(previewCalls).toBe(3);
    expect(textCalls).toBe(3);
  });

  it("pauses on 401, ignores public 200s and null-user 200s, adopts recovered identity, and invalidates cached 401 worktree status once", async () => {
    vi.useFakeTimers();
    let worktreeCalls = 0;
    let meCalls = 0;
    let meState: "alice" | "401" | "header-null" | "bob" = "alice";

    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("/v1/me")) {
        meCalls += 1;
        if (meState === "401") {
          return Promise.resolve(jsonResponse({ detail: "unauthorized" }, 401));
        }
        if (meState === "header-null") {
          return Promise.resolve(jsonResponse({ user_id: null, is_admin: false }, 200));
        }
        return Promise.resolve(
          jsonResponse({ user_id: meState, is_admin: false, preferences: null }, 200),
        );
      }
      if (url.includes("/health") || url.includes("/v1/info")) {
        return Promise.resolve(jsonResponse({ ok: true }, 200));
      }
      if (url.includes("/worktree-status")) {
        worktreeCalls += 1;
        return Promise.resolve(
          meState === "bob"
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
    expect(meCalls).toBeGreaterThanOrEqual(1);
    expect(getCurrentUserId()).toBe("alice");

    // Session expires: worktree-status gets 401 and pauses polling.
    meState = "header-null";
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useWorktreeStatus("conv-auth-recover"), { wrapper });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(worktreeCalls).toBe(1);
    expect(isAuthPollingPaused()).toBe(true);

    // Public 200s and header-mode signed-out 200 ({ user_id: null }) must NOT clear the pause.
    await authenticatedFetch("/health");
    await authenticatedFetch("/v1/info");
    await authenticatedFetch("/v1/me");
    expect(isAuthPollingPaused()).toBe(true);

    // First recovery probe at 5 s gets header-mode 200 { user_id: null } -> stays paused, backs off to 10 s.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
    });
    expect(isAuthPollingPaused()).toBe(true);
    expect(worktreeCalls).toBe(1);

    // Signed-in recovery as "bob" at 10 s backoff -> adopts "bob", clears pause, invalidates worktree status once.
    meState = "bob";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
      await flushMicrotasks();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
      await flushMicrotasks();
    });
    expect(isAuthPollingPaused()).toBe(false);
    expect(getCurrentUserId()).toBe("bob");
    expect(worktreeCalls).toBe(2);
    expect(result.current.data?.own.state).toBe("clean");

    // Negative check: /auth/ wrong-password 401 must not pause polling.
    fetchSpy.mockResolvedValueOnce(jsonResponse({ error: "bad password" }, 401));
    await authenticatedFetch("/auth/users/me/password", { method: "POST" });
    expect(isAuthPollingPaused()).toBe(false);
  });

  it("aborts a stalled /v1/me recovery probe after its 10 s deadline and schedules the next probe", async () => {
    vi.useFakeTimers();
    let meCalls = 0;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("/v1/me")) {
        meCalls += 1;
        if (meCalls === 1) {
          // Never resolves (simulates a stalled fetch / hung body read).
          return new Promise<Response>(() => {});
        }
        return Promise.resolve(jsonResponse({ user_id: "alice", is_admin: false }, 200));
      }
      return Promise.resolve(jsonResponse({ detail: "unauthorized" }, 401));
    });

    const unsub = subscribeAuthPollingPaused(() => {});
    try {
      await authenticatedFetch("/v1/sessions");
      expect(isAuthPollingPaused()).toBe(true);

      // Probe 1 starts at 5 s and hangs.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
        await flushMicrotasks();
      });
      expect(meCalls).toBe(1);
      expect(isAuthPollingPaused()).toBe(true);

      // At +10 s, probe 1 hits the 10 s deadline, clears in-flight, and backs off to 10 s.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
        await flushMicrotasks();
      });
      expect(meCalls).toBe(1);
      expect(isAuthPollingPaused()).toBe(true);

      // At +10 s more, probe 2 fires and clears the pause.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
        await flushMicrotasks();
      });
      expect(meCalls).toBe(2);
      expect(isAuthPollingPaused()).toBe(false);
    } finally {
      unsub();
    }
  });

  it("keys 401 pause to the active server, drops it on switch, ignores late probes, and does not let stale resolveIdentity clear a newer pause", async () => {
    vi.useFakeTimers();
    let resolveStaleBootMe!: (res: Response) => void;
    const staleBootMe = new Promise<Response>((resolve) => {
      resolveStaleBootMe = resolve;
    });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.includes("/v1/me")) return staleBootMe;
      return Promise.resolve(jsonResponse({ detail: "unauthorized" }, 401));
    });

    // Switch to a fresh server so resolveIdentity() starts a brand-new /v1/me request.
    setOmnigentHostConfig({ serverIdentity: "server-stale-race" });
    const bootPromise = resolveIdentity();

    // A 401 arrives AFTER resolveIdentity() started.
    await authenticatedFetch("/v1/sessions");
    expect(isAuthPollingPaused()).toBe(true);

    // The earlier resolveIdentity() resolves 200 — must NOT clear the newer 401 pause.
    resolveStaleBootMe(jsonResponse({ user_id: "alice", is_admin: false }, 200));
    await act(async () => {
      await bootPromise;
      await flushMicrotasks();
    });
    expect(isAuthPollingPaused()).toBe(true);

    // Server switch drops the old pause immediately, and late completions for the old server
    // cannot clear the new server's pause.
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
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
        await flushMicrotasks();
      });

      setOmnigentHostConfig({ serverIdentity: "server-b" });
      expect(isAuthPollingPaused()).toBe(false);

      pauseAuthPolling("server-b");
      expect(isAuthPollingPaused()).toBe(true);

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
