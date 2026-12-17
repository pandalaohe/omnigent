import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "./useConversations";
import {
  ARCHIVE_SESSION_ACTION_EVENT,
  POLL_SESSIONS_ACTION_EVENT,
  SEND_ADVANCE_ACTION_EVENT,
  SEND_ADVANCE_TOAST_DURATION_MS,
  SEND_ADVANCE_TOAST_ID,
  choosePolledConversation,
  dispatchSendAdvance,
  useSessionPollingHotkeys,
} from "./useSessionPollingHotkeys";
import {
  SESSION_NAVIGATION_STORAGE_KEY,
  readSessionNavigationPreferences,
  writeSessionNavigationPreferences,
} from "@/lib/sessionNavigationPreferences";
import { resetReadStateForTests } from "./useUnseenConversations";

const navigate = vi.fn();
const phoneState = vi.hoisted(() => ({ isPhone: true }));
const toastSpy = vi.hoisted(() =>
  Object.assign(vi.fn(), {
    error: vi.fn(),
  }),
);
vi.mock("@/lib/routing", () => ({ useNavigate: () => navigate }));
vi.mock("@/hooks/useIsPhone", () => ({ isPhoneViewport: () => phoneState.isPhone }));
vi.mock("sonner", () => ({ toast: toastSpy }));

function conversation(
  id: string,
  updatedAt = 1,
  overrides: Partial<Conversation> = {},
): Conversation {
  return {
    id,
    title: id,
    updated_at: updatedAt,
    created_at: 1,
    status: "idle",
    archived: false,
    ...overrides,
  } as Conversation;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((next) => {
    resolve = next;
  });
  return { promise, resolve };
}

beforeEach(() => {
  localStorage.clear();
  resetReadStateForTests();
  navigate.mockReset();
  toastSpy.mockReset();
  toastSpy.error.mockReset();
  phoneState.isPhone = true;
});

describe("choosePolledConversation", () => {
  it("jumps to the oldest unacknowledged needs-response row, ahead of unread and plain rows", () => {
    const rows = [
      conversation("active", 4),
      conversation("newer-card", 6, { pending_elicitations_count: 1 }),
      conversation("older-card", 2, { pending_elicitations_count: 1 }),
      conversation("plain-unread", 1),
    ];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "plain-unread",
        needsResponse: (row) => (row.pending_elicitations_count ?? 0) > 0,
      })?.id,
    ).toBe("older-card");
  });

  it("reaches a needs-response row that is background, collapsed, and outside the window", () => {
    const rows = [
      conversation("active", 3),
      conversation("card", 2, { pending_elicitations_count: 2, background_activity_count: 1 }),
      conversation("plain", 1),
    ];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: () => false,
        needsResponse: (row) => row.id === "card",
        isCollapsed: () => true,
        isInsideWindow: (row) => row.id !== "card",
        deprioritizeBackgroundSessions: true,
      })?.id,
    ).toBe("card");
  });

  it("picks the oldest unread row before cycling", () => {
    const rows = [
      conversation("active", 4),
      conversation("newer-unread", 5),
      conversation("older-unread", 2),
      conversation("read", 3),
    ];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "newer-unread" || row.id === "older-unread",
      })?.id,
    ).toBe("older-unread");
  });

  it("keeps background unread rows out of the unread tier while deprioritized, and admits them when not", () => {
    const rows = [
      conversation("active", 4),
      conversation("plain-unread", 5),
      conversation("background-unread", 2, { background_activity_count: 1 }),
      conversation("goal-unread", 3, { goal_state: "paused" }),
    ];
    const unread = (row: Conversation) => row.id !== "active";
    // Background and Goal rows are excluded, although both are older than the plain row.
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: unread,
        deprioritizeBackgroundSessions: true,
      })?.id,
    ).toBe("plain-unread");
    // Setting off: every unread row competes, oldest first.
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: unread,
        deprioritizeBackgroundSessions: false,
      })?.id,
    ).toBe("background-unread");
  });

  it("keeps a foreground-running row in its plain sidebar place", () => {
    const rows = [
      conversation("active", 3),
      conversation("running", 2, { status: "running", foreground_status: "running" }),
      conversation("plain", 1),
    ];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: () => false,
        deprioritizeBackgroundSessions: true,
      })?.id,
    ).toBe("running");
  });

  it("cycles in sidebar order after the active row, wrapping bottom to top", () => {
    const rows = [conversation("a"), conversation("b"), conversation("c"), conversation("d")];
    expect(choosePolledConversation(rows, "b", { isUnread: () => false })?.id).toBe("c");
    expect(choosePolledConversation(rows, "d", { isUnread: () => false })?.id).toBe("a");
  });

  it("skips collapsed rows in the plain cycle but jumps to them when unread", () => {
    const rows = [conversation("active"), conversation("hidden"), conversation("visible")];
    const isCollapsed = (row: Conversation) => row.id === "hidden";
    expect(
      choosePolledConversation(rows, "active", { isUnread: () => false, isCollapsed })?.id,
    ).toBe("visible");
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "hidden",
        isCollapsed,
      })?.id,
    ).toBe("hidden");
  });

  it("skips rows outside the active window in the unread tier and the plain cycle", () => {
    const rows = [conversation("active"), conversation("outside"), conversation("inside")];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "outside",
        isInsideWindow: (row) => row.id !== "outside",
      })?.id,
    ).toBe("inside");
  });

  it("skips visited rows in the plain cycle and returns null when none remain", () => {
    const rows = [conversation("active"), conversation("seen"), conversation("fresh")];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: () => false,
        visited: new Set(["active", "seen"]),
      })?.id,
    ).toBe("fresh");
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: () => false,
        visited: new Set(["active", "seen", "fresh"]),
      }),
    ).toBeNull();
  });

  it("ignores round bookkeeping for needs-response and unread jumps", () => {
    const rows = [
      conversation("active"),
      conversation("card", 2, { pending_elicitations_count: 1 }),
      conversation("unread", 1),
    ];
    const visited = new Set(["active", "card", "unread"]);
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "unread",
        needsResponse: (row) => row.id === "card",
        visited,
      })?.id,
    ).toBe("card");
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "unread",
        visited,
      })?.id,
    ).toBe("unread");
  });

  it("never returns the active row, even with a pending card", () => {
    expect(
      choosePolledConversation(
        [conversation("only", 1, { pending_elicitations_count: 2 })],
        "only",
        {
          isUnread: () => true,
          needsResponse: () => true,
        },
      ),
    ).toBeNull();
  });

  it("stops after Tier 0 and Tier 1 when attentionOnly is enabled", () => {
    const rows = [
      conversation("active", 5),
      conversation("plain-read", 1),
      conversation("unread-bg", 2, { background_activity_count: 1 }),
    ];
    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "unread-bg",
        deprioritizeBackgroundSessions: true,
        attentionOnly: true,
      }),
    ).toBeNull();

    expect(
      choosePolledConversation(rows, "active", {
        isUnread: (row) => row.id === "unread-bg",
        deprioritizeBackgroundSessions: false,
        attentionOnly: true,
      })?.id,
    ).toBe("unread-bg");

    const withCard = [
      conversation("active", 5),
      conversation("plain", 4),
      conversation("card", 3, { pending_elicitations_count: 1 }),
    ];
    expect(
      choosePolledConversation(withCard, "active", {
        isUnread: () => false,
        needsResponse: (row) => (row.pending_elicitations_count ?? 0) > 0,
        attentionOnly: true,
      })?.id,
    ).toBe("card");
  });
});

describe("useSessionPollingHotkeys", () => {
  async function pressAndExpect(targetId: string) {
    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));
    await waitFor(() => expect(navigate).toHaveBeenLastCalledWith(`/c/${targetId}`));
  }

  it("polls from either its keyboard shortcut or the shared action event", async () => {
    const rows = [conversation("a"), conversation("b")];
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "a",
        getConversations: async () => rows,
        isUnread: () => false,
        onArchive: vi.fn(),
      }),
    );

    act(() =>
      window.dispatchEvent(new KeyboardEvent("keydown", { code: "Backquote", altKey: true })),
    );
    await waitFor(() => expect(navigate).toHaveBeenLastCalledWith("/c/b"));

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(2));
  });

  it("limits polling candidates by updated_at when an active window is configured", async () => {
    vi.useFakeTimers({ now: new Date("2027-01-15T12:00:00Z") });
    const nowSeconds = Date.now() / 1000;
    writeSessionNavigationPreferences({
      pollingActiveWindowHours: 2,
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
    });
    const rows = [
      conversation("active", nowSeconds - 10 * 60 * 60),
      conversation("old-unread", nowSeconds - 3 * 60 * 60),
      conversation("recent", nowSeconds - 30 * 60),
    ];
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "active",
        getConversations: async () => rows,
        isUnread: (row) => row.id === "old-unread",
        onArchive: vi.fn(),
      }),
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));
    await vi.runAllTimersAsync();
    expect(navigate).toHaveBeenLastCalledWith("/c/recent");
    vi.useRealTimers();
  });

  it("reaches a needs-response row outside the active window", async () => {
    const nowSeconds = Date.now() / 1000;
    writeSessionNavigationPreferences({
      pollingActiveWindowHours: 1,
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
    });
    const rows = [
      conversation("active", nowSeconds),
      conversation("recent", nowSeconds - 10 * 60),
      conversation("old-card", nowSeconds - 5 * 60 * 60, { pending_elicitations_count: 1 }),
    ];
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "active",
        getConversations: async () => rows,
        isUnread: () => false,
        onArchive: vi.fn(),
      }),
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));

    await waitFor(() => expect(navigate).toHaveBeenLastCalledWith("/c/old-card"));
  });

  it("does nothing when an active window contains no polling candidates", async () => {
    const getConversations = vi
      .fn()
      .mockResolvedValue([conversation("outside", Date.now() / 1000 - 2 * 60 * 60)]);
    writeSessionNavigationPreferences({
      pollingActiveWindowHours: 1,
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
    });
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "outside",
        getConversations,
        onArchive: vi.fn(),
      }),
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));

    await waitFor(() => expect(getConversations).toHaveBeenCalledOnce());
    expect(navigate).not.toHaveBeenCalled();
  });

  it("seeds unread state from newly loaded pages before choosing a target", async () => {
    const rows = [
      conversation("seed-active", 10),
      conversation("seed-unread", 20, { viewer_unread: true }),
      conversation("seed-next", 30),
    ];
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "seed-active",
        getConversations: async () => rows,
        onArchive: vi.fn(),
      }),
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));

    await waitFor(() => expect(navigate).toHaveBeenLastCalledWith("/c/seed-unread"));
  });

  it("recognizes a finished B session as unread from its foreground status", async () => {
    const rows = [
      conversation("active", 10),
      conversation("background-result", 20, {
        status: "running",
        foreground_status: "idle",
        background_activity_count: 1,
        viewer_last_seen: 10,
      }),
      conversation("background-idle", 30, {
        background_activity_count: 1,
        viewer_last_seen: 30,
      }),
    ];
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "active",
        getConversations: async () => rows,
        onArchive: vi.fn(),
      }),
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));

    await waitFor(() => expect(navigate).toHaveBeenLastCalledWith("/c/background-result"));
  });

  it("never treats a foreground-running row as unread, even with the background setting off", async () => {
    writeSessionNavigationPreferences({
      pollingActiveWindowHours: null,
      deprioritizeBackgroundSessions: false,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
    });
    const rows = [
      conversation("active", 3, { viewer_last_seen: 3 }),
      conversation("plain", 2, { viewer_last_seen: 2 }),
      conversation("running", 1, {
        status: "running",
        foreground_status: "running",
        viewer_last_seen: 0,
      }),
    ];
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "active",
        getConversations: async () => rows,
        onArchive: vi.fn(),
      }),
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));

    await waitFor(() => expect(navigate).toHaveBeenLastCalledWith("/c/plain"));
  });

  it("replays the recorded sidebar: unread first, then plain round-robin over B and spinner rows", async () => {
    // Top→bottom: A(BG), B, C(running), D(BG), E, F(BG+unread), G(active), H(running).
    const rows = [
      conversation("A", 8, { background_activity_count: 1 }),
      conversation("B", 7),
      conversation("C", 6, { status: "running", foreground_status: "running" }),
      conversation("D", 5, { background_activity_count: 1 }),
      conversation("E", 4),
      conversation("F", 3, { background_activity_count: 1 }),
      conversation("G", 2),
      conversation("H", 1, { status: "running", foreground_status: "running" }),
    ];
    const unread = new Set(["B", "F"]);
    const props = {
      getConversations: async () => rows,
      isUnread: (row: Conversation) => unread.has(row.id),
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "G" } },
    );

    for (const expected of ["B", "C", "D", "E", "F", "H", "A", "B"]) {
      // Each press continues the round the previous press left behind.
      // eslint-disable-next-line no-await-in-loop
      await pressAndExpect(expected);
      unread.delete(expected); // A visited row stops being unread.
      rerender({ activeId: expected });
    }
  });

  it("cycles the recorded sidebar bottom-to-top when nothing is unread", async () => {
    const rows = [
      conversation("A", 8, { background_activity_count: 1 }),
      conversation("B", 7),
      conversation("C", 6, { status: "running", foreground_status: "running" }),
      conversation("D", 5, { background_activity_count: 1 }),
      conversation("E", 4),
      conversation("F", 3, { background_activity_count: 1 }),
      conversation("G", 2),
      conversation("H", 1, { status: "running", foreground_status: "running" }),
    ];
    const props = {
      getConversations: async () => rows,
      isUnread: () => false,
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "G" } },
    );

    for (const expected of ["H", "A", "B", "C", "D", "E", "F", "G"]) {
      // Each press continues the round the previous press left behind.
      // eslint-disable-next-line no-await-in-loop
      await pressAndExpect(expected);
      rerender({ activeId: expected });
    }
  });

  it("returns to a row whose card is still pending after polling to the next row", async () => {
    const rows = [
      conversation("active", 3),
      conversation("next", 2),
      conversation("card", 1, { pending_elicitations_count: 1 }),
    ];
    const props = {
      getConversations: async () => rows,
      isUnread: () => false,
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "active" } },
    );

    await pressAndExpect("card");
    rerender({ activeId: "card" });
    await pressAndExpect("next");
    rerender({ activeId: "next" });
    await pressAndExpect("card");
  });

  it("anchors the plain cycle at the row a priority jump landed on", async () => {
    const rows = [
      conversation("a", 4),
      conversation("b", 3),
      conversation("c", 2),
      conversation("d", 1),
    ];
    const props = {
      getConversations: async () => rows,
      isUnread: (row: Conversation) => row.id === "c",
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "a" } },
    );

    await pressAndExpect("c");
    rerender({ activeId: "c" });
    await pressAndExpect("d");
  });

  it("never revisits a row early when the sidebar reorders mid-round", async () => {
    let currentRows = [conversation("a", 3), conversation("b", 2), conversation("c", 1)];
    const props = {
      getConversations: async () => currentRows,
      isUnread: () => false,
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "a" } },
    );

    await pressAndExpect("b");
    // b bumps to the top mid-round; the visited set still shields it and a.
    currentRows = [conversation("b", 3), conversation("a", 2), conversation("c", 1)];
    rerender({ activeId: "b" });
    await pressAndExpect("c");
    // Round complete: a new round starts from c and wraps to the top.
    rerender({ activeId: "c" });
    await pressAndExpect("b");
  });

  it("starts a new round from a row the user opened without polling", async () => {
    const rows = [conversation("a", 3), conversation("b", 2), conversation("c", 1)];
    const props = {
      getConversations: async () => rows,
      isUnread: () => false,
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "a" } },
    );

    await pressAndExpect("b");
    // A manual click lands on c: the round restarts there, so a is next.
    rerender({ activeId: "c" });
    await pressAndExpect("a");
  });

  it("starts a new round when the user returns by hand to the last poll target", async () => {
    const rows = [
      conversation("a", 4),
      conversation("b", 3),
      conversation("c", 2),
      conversation("d", 1),
    ];
    const props = {
      getConversations: async () => rows,
      isUnread: (row: Conversation) => row.id === "d",
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "a" } },
    );

    // Poll jumps to the unread d.
    await pressAndExpect("d");
    rerender({ activeId: "d" });
    // Manual clicks b then back to d restart the round at each landing, so a
    // — visited before the jump in the abandoned round — is next again.
    rerender({ activeId: "b" });
    rerender({ activeId: "d" });
    await pressAndExpect("a");
  });

  it("re-jumps to a still-unread row within the same round and continues after it", async () => {
    const rows = [
      conversation("a", 4),
      conversation("b", 3),
      conversation("c", 2),
      conversation("d", 1),
    ];
    const props = {
      getConversations: async () => rows,
      isUnread: (row: Conversation) => row.id === "b",
      onArchive: vi.fn(),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "a" } },
    );

    await pressAndExpect("b");
    rerender({ activeId: "b" });
    await pressAndExpect("c");
    rerender({ activeId: "c" });
    // b is still unread: the unread tier ignores that it was visited this round.
    await pressAndExpect("b");
    rerender({ activeId: "b" });
    // The plain cycle continues after the jump target, skipping visited rows.
    await pressAndExpect("d");
  });

  it("does not navigate from a poll that resolves after the active route changes", async () => {
    const pendingRows = deferred<Conversation[]>();
    const props = {
      activeId: "race-a",
      getConversations: () => pendingRows.promise,
      onArchive: vi.fn().mockResolvedValue(undefined),
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "race-a" } },
    );

    act(() => window.dispatchEvent(new Event(POLL_SESSIONS_ACTION_EVENT)));
    rerender({ activeId: "race-b" });
    await act(async () => {
      pendingRows.resolve([conversation("race-a"), conversation("race-b")]);
      await pendingRows.promise;
    });

    expect(navigate).not.toHaveBeenCalled();
  });

  it("keeps an old active session archivable while filtering the next target", async () => {
    const nowSeconds = Date.now() / 1000;
    localStorage.setItem(
      SESSION_NAVIGATION_STORAGE_KEY,
      JSON.stringify({ pollingActiveWindowHours: 1, nativeMobileHeaderMode: "server" }),
    );
    const rows = [
      conversation("active", nowSeconds - 5 * 60 * 60),
      conversation("recent", nowSeconds - 10 * 60),
    ];
    const onArchive = vi.fn().mockResolvedValue(undefined);
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "active",
        getConversations: async () => rows,
        isUnread: () => false,
        onArchive,
      }),
    );

    act(() => window.dispatchEvent(new Event(ARCHIVE_SESSION_ACTION_EVENT)));

    await waitFor(() =>
      expect(onArchive).toHaveBeenCalledWith(expect.objectContaining({ id: "active" })),
    );
    expect(navigate).toHaveBeenLastCalledWith("/c/recent", { replace: true });
  });

  it("archives the active session then advances by the same tiers", async () => {
    const rows = [
      conversation("a", 3),
      conversation("b", 2, { pending_elicitations_count: 1 }),
      conversation("c", 1),
    ];
    const onArchive = vi.fn().mockResolvedValue(undefined);
    renderHook(() =>
      useSessionPollingHotkeys({
        activeId: "a",
        getConversations: async () => rows,
        isUnread: (row) => row.id === "c",
        onArchive,
      }),
    );

    act(() => window.dispatchEvent(new Event(ARCHIVE_SESSION_ACTION_EVENT)));

    await waitFor(() =>
      expect(onArchive).toHaveBeenCalledWith(expect.objectContaining({ id: "a" })),
    );
    expect(navigate).toHaveBeenLastCalledWith("/c/b", { replace: true });
  });

  it("archives the trigger-time session without overriding a newer route", async () => {
    const pendingRows = deferred<Conversation[]>();
    const onArchive = vi.fn().mockResolvedValue(undefined);
    const props = {
      getConversations: () => pendingRows.promise,
      isUnread: () => false,
      onArchive,
    };
    const { rerender } = renderHook(
      ({ activeId }) => useSessionPollingHotkeys({ ...props, activeId }),
      { initialProps: { activeId: "archive-a" } },
    );

    act(() => window.dispatchEvent(new Event(ARCHIVE_SESSION_ACTION_EVENT)));
    rerender({ activeId: "archive-b" });
    await act(async () => {
      pendingRows.resolve([conversation("archive-a"), conversation("archive-b")]);
      await pendingRows.promise;
    });

    await waitFor(() =>
      expect(onArchive).toHaveBeenCalledWith(expect.objectContaining({ id: "archive-a" })),
    );
    expect(navigate).not.toHaveBeenCalled();
  });

  describe("send-advance", () => {
    it("does nothing when advanceAfterSend is off", async () => {
      const rows = [
        conversation("s1", 2),
        conversation("s2", 1, { pending_elicitations_count: 1, title: "Waiting review" }),
      ];
      const getConversations = vi.fn().mockResolvedValue(rows);
      renderHook(() =>
        useSessionPollingHotkeys({
          activeId: "s1",
          getConversations,
          isUnread: () => true,
          onArchive: vi.fn(),
        }),
      );

      act(() => dispatchSendAdvance("s1"));
      await act(async () => Promise.resolve());

      expect(getConversations).not.toHaveBeenCalled();
      expect(navigate).not.toHaveBeenCalled();
    });

    it("gates phone-only mode on isPhoneViewport and allows everywhere on desktop", async () => {
      const rows = [
        conversation("s1", 2),
        conversation("s2", 1, { pending_elicitations_count: 1, title: "Waiting review" }),
      ];
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "phone",
      });
      phoneState.isPhone = false;
      const getConversations = vi.fn().mockResolvedValue(rows);
      renderHook(() =>
        useSessionPollingHotkeys({
          activeId: "s1",
          getConversations,
          isUnread: () => false,
          onArchive: vi.fn(),
        }),
      );

      act(() => dispatchSendAdvance("s1"));
      await act(async () => Promise.resolve());
      expect(navigate).not.toHaveBeenCalled();

      phoneState.isPhone = true;
      act(() => dispatchSendAdvance("s1"));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/s2"));

      navigate.mockClear();
      phoneState.isPhone = false;
      act(() =>
        writeSessionNavigationPreferences({
          ...readSessionNavigationPreferences(),
          advanceAfterSend: "everywhere",
        }),
      );
      act(() => dispatchSendAdvance("s1"));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/s2"));
    });

    it("stays put with no toast when no other session needs attention", async () => {
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "everywhere",
      });
      const rows = [conversation("s1", 2), conversation("plain", 1)];
      renderHook(() =>
        useSessionPollingHotkeys({
          activeId: "s1",
          getConversations: async () => rows,
          isUnread: () => false,
          onArchive: vi.fn(),
        }),
      );

      act(() =>
        window.dispatchEvent(
          new CustomEvent(SEND_ADVANCE_ACTION_EVENT, { detail: { fromSessionId: "s1" } }),
        ),
      );
      await act(async () => Promise.resolve());

      expect(navigate).not.toHaveBeenCalled();
      expect(toastSpy).not.toHaveBeenCalled();
    });

    it("shows a quiet Back toast, truncates long titles, and navigates back on click", async () => {
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "everywhere",
      });
      const longTitle = "A".repeat(60);
      const rows = [
        conversation("s1", 2),
        conversation("s2", 1, { pending_elicitations_count: 1, title: longTitle }),
      ];
      renderHook(() =>
        useSessionPollingHotkeys({
          activeId: "s1",
          getConversations: async () => rows,
          isUnread: () => false,
          onArchive: vi.fn(),
        }),
      );

      act(() => dispatchSendAdvance("s1"));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/s2"));
      expect(toastSpy).toHaveBeenCalledTimes(1);
      const [message, opts] = toastSpy.mock.calls[0] as [
        string,
        {
          id: string;
          duration: number;
          testId: string;
          action: { label: string; onClick: () => void };
        },
      ];
      expect(message).toBe(`Moved to ${"A".repeat(47)}…`);
      expect(opts.id).toBe(SEND_ADVANCE_TOAST_ID);
      expect(opts.duration).toBe(SEND_ADVANCE_TOAST_DURATION_MS);
      expect(opts.testId).toBe("send-advance-toast-item");
      expect(opts.action.label).toBe("Back");
      act(() => opts.action.onClick());
      expect(navigate).toHaveBeenLastCalledWith("/c/s1");
    });

    it("falls back to Untitled session when the target title is empty", async () => {
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "everywhere",
      });
      const rows = [
        conversation("s1", 2),
        conversation("s2", 1, { pending_elicitations_count: 1, title: "   " }),
      ];
      renderHook(() =>
        useSessionPollingHotkeys({
          activeId: "s1",
          getConversations: async () => rows,
          isUnread: () => false,
          onArchive: vi.fn(),
        }),
      );

      act(() => dispatchSendAdvance("s1"));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/s2"));
      expect(toastSpy).toHaveBeenCalledWith(
        "Moved to Untitled session",
        expect.objectContaining({ id: SEND_ADVANCE_TOAST_ID }),
      );
    });

    it("does not jump if the active route or route visit changed before or during list loading", async () => {
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "everywhere",
      });
      const pendingRows = deferred<Conversation[]>();
      const { rerender } = renderHook(
        ({ activeId, routeKey }: { activeId: string; routeKey?: string }) =>
          useSessionPollingHotkeys({
            activeId,
            routeKey,
            getConversations: () => pendingRows.promise,
            isUnread: () => true,
            onArchive: vi.fn(),
          }),
        { initialProps: { activeId: "s1", routeKey: "k1:/c/s1:s1" } },
      );

      // Mismatched source session or mismatched route visit is ignored immediately.
      act(() => dispatchSendAdvance("other-session"));
      act(() => dispatchSendAdvance("s1", "stale-key:/c/s1:s1"));
      expect(navigate).not.toHaveBeenCalled();

      // Route changed while list load is in flight.
      act(() => dispatchSendAdvance("s1", "k1:/c/s1:s1"));
      rerender({ activeId: "s3", routeKey: "k2:/c/s3:s3" });
      await act(async () => {
        pendingRows.resolve([
          conversation("s1", 3),
          conversation("s2", 1, { pending_elicitations_count: 1 }),
        ]);
        await pendingRows.promise;
      });
      expect(navigate).not.toHaveBeenCalled();

      // Switching to /canvas/c/s1 keeps activeId === "s1" but changes the route visit.
      const pendingCanvasRows = deferred<Conversation[]>();
      const canvasHook = renderHook(
        ({ activeId, routeKey }: { activeId: string; routeKey?: string }) =>
          useSessionPollingHotkeys({
            activeId,
            routeKey,
            getConversations: () => pendingCanvasRows.promise,
            isUnread: () => true,
            onArchive: vi.fn(),
          }),
        { initialProps: { activeId: "s1", routeKey: "k1:/c/s1:s1" } },
      );
      act(() => dispatchSendAdvance("s1", "k1:/c/s1:s1"));
      canvasHook.rerender({ activeId: "s1", routeKey: "k2:/canvas/c/s1:s1" });
      await act(async () => {
        pendingCanvasRows.resolve([
          conversation("s1", 3),
          conversation("s2", 1, { pending_elicitations_count: 1 }),
        ]);
        await pendingCanvasRows.promise;
      });
      expect(navigate).not.toHaveBeenCalled();
      canvasHook.unmount();

      // Leaving s1 and returning (even with the same location key via Back) invalidates the visit.
      const pendingRevisitRows = deferred<Conversation[]>();
      const revisitHook = renderHook(
        ({ activeId, routeKey }: { activeId: string; routeKey?: string }) =>
          useSessionPollingHotkeys({
            activeId,
            routeKey,
            getConversations: () => pendingRevisitRows.promise,
            isUnread: () => true,
            onArchive: vi.fn(),
          }),
        { initialProps: { activeId: "s1", routeKey: "k1:/c/s1:s1" } },
      );
      act(() => dispatchSendAdvance("s1", "k1:/c/s1:s1"));
      revisitHook.rerender({ activeId: "s3", routeKey: "k2:/c/s3:s3" });
      revisitHook.rerender({ activeId: "s1", routeKey: "k1:/c/s1:s1" });
      await act(async () => {
        pendingRevisitRows.resolve([
          conversation("s1", 3),
          conversation("s2", 1, { pending_elicitations_count: 1 }),
        ]);
        await pendingRevisitRows.promise;
      });
      expect(navigate).not.toHaveBeenCalled();
    });

    it("cancels phone-only advance if viewport shrinks/expands off phone during list loading", async () => {
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "phone",
      });
      phoneState.isPhone = true;
      const pendingRows = deferred<Conversation[]>();
      renderHook(() =>
        useSessionPollingHotkeys({
          activeId: "s1",
          getConversations: () => pendingRows.promise,
          isUnread: () => false,
          onArchive: vi.fn(),
        }),
      );

      act(() => dispatchSendAdvance("s1"));
      phoneState.isPhone = false;
      await act(async () => {
        pendingRows.resolve([
          conversation("s1", 2),
          conversation("s2", 1, { pending_elicitations_count: 1 }),
        ]);
        await pendingRows.promise;
      });

      expect(navigate).not.toHaveBeenCalled();
      expect(toastSpy).not.toHaveBeenCalled();
    });

    it("lets manual Poll start a fresh round from the target without skipping the source", async () => {
      writeSessionNavigationPreferences({
        ...readSessionNavigationPreferences(),
        advanceAfterSend: "everywhere",
      });
      let hasCard = true;
      // Circular order after s2 wraps to s1, then s3.
      const rows = [conversation("s1", 3), conversation("s3", 2), conversation("s2", 1)];
      const { rerender } = renderHook(
        ({ activeId }) =>
          useSessionPollingHotkeys({
            activeId,
            getConversations: async () =>
              rows.map((r) =>
                r.id === "s2" && hasCard ? { ...r, pending_elicitations_count: 1 } : r,
              ),
            isUnread: () => false,
            onArchive: vi.fn(),
          }),
        { initialProps: { activeId: "s1" } },
      );

      // Auto-advance jumps s1 -> s2.
      act(() => dispatchSendAdvance("s1"));
      await waitFor(() => expect(navigate).toHaveBeenLastCalledWith("/c/s2"));

      // With the card cleared on arrival, the next manual Poll should start a
      // fresh round at s2 and visit s1 next instead of skipping s1 as visited.
      hasCard = false;
      rerender({ activeId: "s2" });
      await pressAndExpect("s1");
    });
  });
});
