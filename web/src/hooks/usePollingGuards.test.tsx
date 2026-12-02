import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useComments } from "./useComments";
import { useHostTerminals } from "./useHostTerminals";
import { useLinkedTerminals } from "./useLinkedTerminals";
import { usePullRequestReviewThreads } from "./usePullRequestReviewThreads";
import { useRunnerHealth } from "./useRunnerHealth";
import { useSessionItems } from "./useSessionItems";
import { useSessionLiveMcpServers } from "./useSessionLiveMcpServers";
import { useSkills } from "./useSkills";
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
  setAuthPollingPaused,
} from "@/lib/authPollingGate";
import type { ServerInfo } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";

const SERVER_INFO = {
  version: "0.24.0",
  accounts: false,
  worktree_status: true,
} as unknown as ServerInfo;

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

describe("UI polling guards (temp sessions, disconnected resources, 401 pause)", () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    clearAuthPollingPaused();
    fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse({}));
  });

  afterEach(() => {
    clearAuthPollingPaused();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("never fetches worktree-status or session resources for temp:* session ids", () => {
    const { wrapper } = makeWrapper();
    const tempId = "temp:deadbeef01234567";

    renderHook(() => useWorktreeStatus(tempId), { wrapper });
    renderHook(() => useLinkedTerminals(tempId), { wrapper });
    renderHook(
      () =>
        usePullRequestReviewThreads(tempId, "https://github.com/org/repo/pull/1", null, "r1", true),
      { wrapper },
    );
    renderHook(() => useSkills({ target: { sessionId: tempId } }), { wrapper });
    renderHook(() => useSessionLiveMcpServers(tempId, true), { wrapper });
    renderHook(() => useWorkspaceFileIndex(tempId, "app", { enabled: true }), { wrapper });
    renderHook(() => useWorkspaceFileSearch(tempId, "app"), { wrapper });
    renderHook(() => useWorkspaceFileExists(tempId, "src/index.ts"), { wrapper });
    renderHook(() => useWorkspaceDirectory(tempId, "src"), { wrapper });
    renderHook(() => useComments(tempId), { wrapper });
    renderHook(() => useSessionItems(tempId, 5_000), { wrapper });
    renderHook(() => useRunnerHealth([{ id: tempId }]), { wrapper });

    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("stops host terminal polling on 409 disconnected while keeping polling on 200", async () => {
    vi.useFakeTimers();
    fetchSpy.mockResolvedValue(jsonResponse({ detail: "host offline" }, 409));
    const { wrapper } = makeWrapper();

    renderHook(() => useHostTerminals("host-offline", true), { wrapper });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(12_000);
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Negative check: an online host returning 200 keeps polling at its 3 s cadence.
    fetchSpy.mockClear();
    fetchSpy.mockResolvedValue(jsonResponse({ terminals: [] }, 200));
    const online = makeWrapper();
    renderHook(() => useHostTerminals("host-online", true), { wrapper: online.wrapper });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_100);
    });
    expect(fetchSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("stops worktree-status polling on 409/404 and keeps polling on 200", async () => {
    vi.useFakeTimers();
    fetchSpy.mockResolvedValue(jsonResponse({ detail: "not found" }, 404));
    const { wrapper } = makeWrapper();

    renderHook(() => useWorktreeStatus("conv-missing"), { wrapper });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Negative check: healthy 200 keeps polling every 25 s.
    fetchSpy.mockClear();
    fetchSpy.mockResolvedValue(
      jsonResponse({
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
      }),
    );
    const live = makeWrapper();
    renderHook(() => useWorktreeStatus("conv-live"), { wrapper: live.wrapper });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_100);
    });
    expect(fetchSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("pauses runner-health polling on 401 and resumes after re-auth", async () => {
    vi.useFakeTimers();
    fetchSpy.mockResolvedValue(jsonResponse({ detail: "Authentication required" }, 401));
    const sessions = [{ id: "conv-auth-1" }];
    const { wrapper } = makeWrapper();

    renderHook(() => useRunnerHealth(sessions), { wrapper });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(isAuthPollingPaused()).toBe(true);

    // While paused on 401, advancing time must not fire more polls.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Re-auth clears the pause and polling resumes immediately.
    fetchSpy.mockResolvedValue(
      jsonResponse({
        sessions: {
          "conv-auth-1": { runner_online: true, host_online: true, host_version: "0.24.0" },
        },
      }),
    );
    act(() => {
      clearAuthPollingPaused();
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(isAuthPollingPaused()).toBe(false);
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });

  it("sets 401 polling pause on API 401, clears on 200, and ignores /auth/ wrong-password 401", async () => {
    // Negative check: /auth/ wrong-password 401 must not pause polling.
    fetchSpy.mockResolvedValueOnce(jsonResponse({ error: "bad password" }, 401));
    await authenticatedFetch("/auth/users/me/password", { method: "POST" });
    expect(isAuthPollingPaused()).toBe(false);

    // API 401 pauses polling.
    fetchSpy.mockResolvedValueOnce(jsonResponse({ detail: "unauthorized" }, 401));
    await authenticatedFetch("/v1/sessions");
    expect(isAuthPollingPaused()).toBe(true);

    // Unauthenticated /v1/info 200 must NOT clear the 401 pause.
    fetchSpy.mockResolvedValueOnce(jsonResponse({ version: "0.24.0" }, 200));
    await authenticatedFetch("/v1/info");
    expect(isAuthPollingPaused()).toBe(true);

    // Authenticated 200 clears the pause (re-auth succeeded).
    fetchSpy.mockResolvedValueOnce(jsonResponse({ data: [] }, 200));
    await authenticatedFetch("/v1/sessions");
    await waitFor(() => expect(isAuthPollingPaused()).toBe(false));

    // Direct setter sanity check.
    setAuthPollingPaused(true);
    expect(isAuthPollingPaused()).toBe(true);
    clearAuthPollingPaused();
    expect(isAuthPollingPaused()).toBe(false);
  });
});
