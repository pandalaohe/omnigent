import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useMemo, type PropsWithChildren } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type * as SessionsApi from "@/lib/sessionsApi";
import * as identity from "@/lib/identity";
import { handOverStoppedSession } from "./taskBoardDigestApi";
import { TaskBoardOverview } from "./TaskBoardOverview";
import { mergeOverviewWithSessions, type OverviewResponse } from "./taskBoardOverviewData";
import { boardDefaults } from "./taskBoardPreferences";
import {
  RecoveryContext,
  StoppedSessionActions,
  TaskBoardStoppedList,
  useBoardSessionActions,
} from "./TaskBoardStopped";
import {
  sessionActivityState,
  splitStoppedSessions,
  useSessionHoldClock,
} from "./taskBoardLiveness";
import { isMovingBoardSession } from "./taskBoardSessionData";
import type { BoardSession } from "./taskBoardNative";
import { BoardTabState } from "./taskBoardTabState";

const { send, notify, dismiss, success, error, info } = vi.hoisted(() => ({
  send: vi.fn(),
  notify: vi.fn(),
  dismiss: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  sendUserMessage: send,
}));
vi.mock("sonner", () => ({
  toast: Object.assign(notify, { dismiss, success, error, info }),
}));

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  cleanup();
});

it("separates visible actions from ordinary history without counting mirrors or shared sessions", () => {
  const idle: BoardSession = {
    id: "idle",
    status: "idle",
    liveness: "stopped",
    updated_at: 100,
    viewer_unread: true,
  };
  const failure: BoardSession = {
    ...idle,
    id: "failure",
    liveness: "failed",
    status: "failed",
    viewer_unread: false,
  };
  const reply: BoardSession = { ...idle, id: "reply", reply_state: "needs_reply" };
  const rows = [
    idle,
    failure,
    reply,
    { ...failure, id: "seen", viewer_last_seen: 101 },
    { ...failure, id: "shared", owner: "other" },
    { ...failure, id: "hidden", labels: { "omnigent.wrapper": "codex-native-ui-subagent" } },
    { ...failure, id: "acp", labels: { "omnigent.acp.subagent_id": "agent" } },
    { ...reply, id: "side", labels: { "omnigent.side_chat": "1" } },
    { ...reply, id: "archived", archived: true },
    { ...reply, id: "child", parent_session_id: "idle" },
    reply,
  ];
  const { attention, history } = splitStoppedSessions(rows, 200000, "viewer");
  expect(attention.map((row) => row.id)).toEqual(["failure", "seen"]);
  expect(history.map((row) => row.id)).toEqual(["idle", "reply"]);
});

it.each([107000, 320000])(
  "keeps both actions available on cold sessions at %i tokens",
  (tokens) => {
    const row: BoardSession = {
      id: "root",
      title: "Interrupted",
      status: "idle",
      liveness: "stopped",
      warm_state: "cold",
      recovery: {
        session_id: "root",
        kind: "session_recovery",
        title: "Interrupted",
        category: "interrupted_mid_turn",
        project_key: "",
        project_name: "",
        ask_id: null,
        source: null,
        uid: null,
        status: "not_moving",
        reason_code: "session_stopped",
        reason_text: "",
        waiting_note: null,
        blocker_title: null,
        current_sessions: ["root"],
        pending_offer: null,
        affected_count: 0,
        actions: ["resume", "handover"],
        updated_at: "",
        context_tokens: tokens,
        context_window: 1000000,
      },
    };
    const actions = {
      pending: new Set<string>(),
      continueSession: vi.fn(),
      handOver: vi.fn(),
      setArchived: vi.fn(),
      archivePendingId: undefined,
    };
    render(
      <>
        <RecoveryContext row={row} />
        <StoppedSessionActions actions={actions} row={row} />
      </>,
    );
    expect(screen.getByText("Cold")).toBeVisible();
    expect(screen.getByText(`${tokens / 1000}k / 1M`)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Hand over to new session" }));
    expect(actions.continueSession).toHaveBeenCalledWith("root", row);
    expect(actions.handOver).toHaveBeenCalledWith(row);
  },
);

it("requests extractive succession and reports pending separately from success", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(Response.json({ id: "new" }))
    .mockResolvedValueOnce(Response.json({ status: "pending" }));
  await expect(handOverStoppedSession("old")).resolves.toEqual({ id: "new", pending: true });
  expect(fetch.mock.calls[0][0]).toBe("/v1/sessions/old/successor");
  expect(fetch.mock.calls[1][0]).toBe("/v1/sessions/old/succession");
  for (const [, options] of fetch.mock.calls)
    expect(options?.headers).toMatchObject({ "X-Omnigent-If-Stopped": "1" });
  expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({
    target_session_id: "new",
    allow_empty: true,
    extractive_handover: true,
  });
  fetch.mockResolvedValueOnce(
    Response.json({ error: { message: "Not available" } }, { status: 409 }),
  );
  await expect(handOverStoppedSession("old")).rejects.toThrow("Not available");
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("holds a single Continue for four seconds and Undo cancels the actual send", async () => {
  vi.useFakeTimers();
  notify.mockReturnValue("continue-toast");
  send.mockResolvedValue({ queued: true });
  const client = new QueryClient();
  const wrapper = ({ children }: PropsWithChildren) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const sessions: BoardSession[] = [
    { id: "session-1", liveness: "stopped", status: "idle" },
    { id: "session-2", liveness: "stopped", status: "idle" },
  ];
  const { result, unmount, rerender } = renderHook(useBoardSessionActions, {
    wrapper,
    initialProps: new Map(sessions.map((row) => [row.id, row])),
  });

  act(() => {
    result.current.continueSession("session-1");
    result.current.continueSession("session-1");
  });
  expect(notify).toHaveBeenCalledTimes(1);
  expect(result.current.pending.has("session-1")).toBe(true);
  expect(send).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTimeAsync(3999));
  expect(send).not.toHaveBeenCalled();

  act(() => notify.mock.calls[0][1].action.onClick());
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(send).not.toHaveBeenCalled();
  expect(result.current.pending.has("session-1")).toBe(false);

  act(() => result.current.continueSession("session-1"));
  await act(async () => vi.advanceTimersByTimeAsync(4000));
  expect(send).toHaveBeenCalledExactlyOnceWith("session-1", "Continue", undefined, {
    onlyIfStopped: true,
  });
  expect(success).toHaveBeenCalledTimes(1);
  send.mockResolvedValueOnce({ queued: false, denied: true });
  act(() => result.current.continueSession("session-1"));
  await act(async () => vi.advanceTimersByTimeAsync(4000));
  expect(success).toHaveBeenCalledTimes(1);
  expect(error).toHaveBeenCalledTimes(1);
  act(() => result.current.continueSession("session-1"));
  rerender(
    new Map([
      [sessions[0].id, { ...sessions[0], liveness: "running", status: "running" }],
      [sessions[1].id, sessions[1]],
    ]),
  );
  await act(async () => vi.advanceTimersByTimeAsync(4000));
  expect(info).toHaveBeenCalledTimes(1);
  expect(send).toHaveBeenCalledTimes(2);
  act(() => result.current.continueSession("session-2"));
  unmount();
  await vi.advanceTimersByTimeAsync(4000);
  expect(send).toHaveBeenCalledTimes(2);
  client.clear();
});

it("moves rows out of the idle hold at their own deadlines with one timer", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-01-01T00:02:00Z"));
  const rows: BoardSession[] = [1, 5].map((delay) => ({
    id: String(delay),
    status: "idle",
    liveness: "settling",
    idle_since: Date.now() / 1000 - 120 + delay,
  }));
  const { result, unmount } = renderHook(() => {
    const now = useSessionHoldClock(rows, true);
    return rows.map((row) => sessionActivityState(row, now));
  });
  expect(result.current).toEqual(["settling", "settling"]);
  expect(vi.getTimerCount()).toBe(1);
  act(() => vi.advanceTimersByTime(1000));
  expect(result.current).toEqual(["stopped", "settling"]);
  expect(vi.getTimerCount()).toBe(1);
  act(() => vi.advanceTimersByTime(4000));
  expect(result.current).toEqual(["stopped", "stopped"]);
  expect(vi.getTimerCount()).toBe(0);
  unmount();
});

function TabStateWrapper({ children }: PropsWithChildren) {
  const tabState = useMemo(() => new Map<string, unknown>(), []);
  return <BoardTabState.Provider value={tabState}>{children}</BoardTabState.Provider>;
}

it("switches all three Overview KPI cards inline across Stopped, Moving, and Nobody working", () => {
  const client = new QueryClient();
  const overview: OverviewResponse = {
    asOf: "2026-12-14T03:00:00Z",
    project: null,
    tiles: {
      done24: 1,
      done24Projects: 1,
      now: 2,
      otherOpen: 3,
      shelved: 0,
      stalled: 1,
      waitingTasks: 0,
      runningTasks: 1,
    },
    waiting: {
      decide: [],
      stalled: [
        {
          source: "feed",
          uid: "u-stalled-1",
          key: "TKB-10",
          title: "Unattended smoke item",
          projectKey: "proj-1",
          groupId: "TKB",
          progress: "in-process",
          state: "stalled",
          plannedAt: null,
          scheduled: false,
          liveSessions: [],
          workedSessions: [],
          updated: "2026-12-10T00:00:00Z",
        },
      ],
    },
    now: { total: 1, items: [] },
    sessions: {
      stopped: 1,
      failed: 0,
      moving: { running: 1, background: 0, timer: 0, stuck: 0 },
      by_project: [{ project: "proj-1", stopped: 1, moving: 1 }],
    },
    timeline: {
      pastFrom: "2026-12-13T03:00:00Z",
      now: "2026-12-14T03:00:00Z",
      futureTo: "2026-12-14T15:00:00Z",
      done24Total: 1,
      started24Total: 1,
      done6h: [],
      done2h: [],
      started6h: [],
      started3h: [],
      earlier: { count: 0, items: [] },
      future12h: { count: 0, items: [] },
      later: { count: 0, items: [] },
      unplannedTodo: { count: 0, items: [] },
      sourcesWithoutPlanned: [],
    },
    projects: [
      {
        key: "proj-1",
        name: "Omnigent",
        now: 1,
        wait: 0,
        run: 1,
        rest: 0,
        open: 1,
        shelved: 0,
        done24: 1,
        stalled: 1,
      },
    ],
  };
  const stoppedRow: BoardSession = {
    id: "sess-stop-1",
    title: "Stopped task session",
    liveness: "stopped",
    status: "idle",
    project_id: "proj-1",
  };
  const movingRow: BoardSession = {
    id: "sess-move-1",
    title: "Active moving worker",
    liveness: "running",
    status: "running",
    project_id: "proj-1",
  };
  const merged = mergeOverviewWithSessions(overview, [], []);
  const onOpenMovingSessions = vi.fn();
  const projectNames = new Map([["proj-1", "Omnigent"]]);
  const hostNames = new Map<string, string>();
  const actions = {
    pending: new Set<string>(),
    continueSession: vi.fn(),
    handOver: vi.fn(),
    setArchived: vi.fn(),
    archivePendingId: undefined,
  };

  const scrollObservedText: string[] = [];
  const scrollIntoViewMock = vi.fn(function (this: Element) {
    scrollObservedText.push(this.textContent ?? "");
  });
  const origScrollIntoView = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = scrollIntoViewMock;
  try {
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <TabStateWrapper>
            <TaskBoardOverview
              merged={merged}
              hosts={[]}
              accounts={[]}
              preferences={boardDefaults}
              hostsLoading={false}
              hostsFailed={false}
              onRetryHosts={vi.fn()}
              stopped={{
                rows: [stoppedRow],
                history: [],
                count: 1,
                now: Date.now(),
                loading: false,
                failed: false,
                retry: vi.fn(),
                actions,
                askPrefixes: [],
                projectNames,
                hostNames,
                onSelectTask: vi.fn(),
                onSelectSession: vi.fn(),
                onOpenSessions: vi.fn(),
              }}
              movingList={{
                rows: [movingRow],
                count: 1,
                loading: false,
                failed: false,
                retry: vi.fn(),
                now: Date.now(),
                projectNames,
                hostNames,
                onSelectTask: vi.fn(),
                onSelectSession: vi.fn(),
                onOpenSessions: onOpenMovingSessions,
              }}
              unattendedTasks={overview.waiting.stalled}
              updatePreferences={vi.fn()}
              onExpandTimeline={vi.fn()}
              onSelectTask={vi.fn()}
              onSelectProject={vi.fn()}
              onOpenSessions={() => onOpenMovingSessions()}
            />
          </TabStateWrapper>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const allPill = screen.getByRole("button", { name: "All projects" });
    const needPill = screen.getByRole("button", { name: /^Needs action · 1\b/ });
    const stoppedPill = screen.getByRole("button", { name: /^Stopped · 1\b/ });
    const runningPill = screen.getByRole("button", { name: /^Running · 1\b/ });

    expect(allPill).toHaveAttribute("aria-pressed", "true");
    expect(needPill).toHaveAttribute("aria-pressed", "false");
    expect(stoppedPill).toHaveAttribute("aria-pressed", "false");
    expect(runningPill).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(stoppedPill);
    expect(stoppedPill).toHaveAttribute("aria-pressed", "true");
    expect(allPill).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("Stopped task session")).toBeInTheDocument();

    fireEvent.click(runningPill);
    expect(runningPill).toHaveAttribute("aria-pressed", "true");
    expect(stoppedPill).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("Omnigent")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "View in Sessions" }));
    expect(onOpenMovingSessions).toHaveBeenCalledTimes(1);

    fireEvent.click(needPill);
    expect(needPill).toHaveAttribute("aria-pressed", "true");
    expect(runningPill).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText(/Unattended smoke item/)).toBeInTheDocument();

    fireEvent.click(stoppedPill);
    expect(stoppedPill).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Stopped task session")).toBeInTheDocument();
    expect(scrollIntoViewMock).not.toHaveBeenCalled();
  } finally {
    Element.prototype.scrollIntoView = origScrollIntoView;
  }
  void TaskBoardStoppedList;
  client.clear();
});

it("excludes runner-disconnected running sessions without liveness from Overview Moving rows", () => {
  const disconnectedRunner: BoardSession = {
    id: "sess-no-runner",
    status: "running",
    host_id: "h-1",
    hostObservation: { hostId: "h-1", hostOnline: true, runnerOnline: false },
  };
  const liveRunner: BoardSession = {
    id: "sess-live-runner",
    status: "running",
    host_id: "h-1",
    hostObservation: { hostId: "h-1", hostOnline: true, runnerOnline: true },
  };
  const sessionMap = new Map([
    [disconnectedRunner.id, disconnectedRunner],
    [liveRunner.id, liveRunner],
  ]);
  const offlineHosts = new Set<string>();
  expect(isMovingBoardSession(disconnectedRunner, sessionMap, offlineHosts, null)).toBe(false);
  expect(isMovingBoardSession(liveRunner, sessionMap, offlineHosts, null)).toBe(true);
});
