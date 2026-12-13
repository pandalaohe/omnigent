import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { PropsWithChildren } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type * as SessionsApi from "@/lib/sessionsApi";
import { useBoardSessionActions } from "./TaskBoardStopped";
import {
  sessionActivityState,
  splitStoppedSessions,
  useSessionHoldClock,
} from "./taskBoardLiveness";
import type { BoardSession } from "./taskBoardNative";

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
  vi.clearAllMocks();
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
  expect(attention.map((row) => row.id)).toEqual(["failure", "reply"]);
  expect(history.map((row) => row.id)).toEqual(["idle", "seen", "child"]);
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
