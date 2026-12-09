import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  boardDefaults,
  BOARD_PREFERENCES_KEY,
  BoardRefreshContext,
  useBoardCadence,
  useBoardPreferences,
} from "./taskBoardPreferences";
import { TaskBoardDisplaySettings } from "./TaskBoardDisplaySettings";
import { readRouteView } from "./taskBoardRouteView";
import { quotaAccounts, TaskBoardQuotaBand, TaskBoardQuotaPanel } from "./TaskBoardQuota";
import { hostReading, rankedHosts, TaskBoardHostsPanel } from "./TaskBoardHosts";
import { boardAttention } from "./boardAttentionData";
import { usageBoardData } from "@/pages/usageBoard/usageBoardFixtures";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import { detailLevel } from "./taskBoardRouteData";
import type { BoardTask } from "./taskBoardData";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useBoardSidePanel } from "./SidePanel";
import type { AttentionRow } from "./boardAttentionData";
import { MemoryRouter } from "react-router-dom";
import { TaskBoardAttention } from "./TaskBoardAttention";
import { PALETTES } from "@/lib/themePalette";
import {
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
  LEGACY_BOARD_DISPLAY_KEY,
  LEGACY_BOARD_ROUTE_VIEW_KEY,
} from "@/lib/userPreferencesSync";

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  resetUserPreferencesSyncForTests();
  vi.restoreAllMocks();
});

it("shows a failed server save while keeping the legacy display and pins after rejection", async () => {
  vi.useFakeTimers();
  localStorage.setItem(
    LEGACY_BOARD_DISPLAY_KEY,
    JSON.stringify({ theme: "dark", defaultView: "routes" }),
  );
  localStorage.setItem(
    LEGACY_BOARD_ROUTE_VIEW_KEY,
    JSON.stringify({ pins: { groups: [], tasks: ["first"] } }),
  );
  const server = { version: 1, settings: { task_board: { replyTier: true } } };
  const fetcher = vi
    .fn()
    .mockResolvedValue(Response.json({ detail: "Invalid preference update" }, { status: 422 }));
  await initializeUserPreferencesSync(server, fetcher, "owner");
  const hook = renderHook(useBoardPreferences);
  expect(hook.result.current[0].defaultView).toBe("routes");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(251);
  });
  expect(hook.result.current[2]).toBe("failed");
  expect(hook.result.current[0].theme).toBe("dark");
  expect(localStorage.getItem(LEGACY_BOARD_ROUTE_VIEW_KEY)).toContain("first");
  expect(readRouteView().pins.tasks).toEqual(["first"]);
  render(
    <TaskBoardDisplaySettings
      preferences={hook.result.current[0]}
      update={hook.result.current[1]}
      storage={hook.result.current[2]}
      sources={[]}
      accounts={[]}
    />,
  );
  expect(screen.getByRole("status").textContent).toContain("The server could not save");
  vi.useRealTimers();
});
it("keeps the opening default separate from the current tab and resets display only", () => {
  function Settings() {
    const [preferences, update, storage] = useBoardPreferences();
    return (
      <TaskBoardDisplaySettings
        preferences={preferences}
        update={update}
        storage={storage}
        sources={[]}
        accounts={[]}
      />
    );
  }
  const first = render(<Settings />);
  fireEvent.click(screen.getByRole("radio", { name: "History" }));
  expect(JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY)!).defaultView).toBe("history");
  first.unmount();
  const hook = renderHook(useBoardPreferences);
  expect(hook.result.current[0].view).toBe("history");
  hook.unmount();
  render(<Settings />);
  fireEvent.click(screen.getByRole("button", { name: "Restore defaults" }));
  expect(JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY)!)).toMatchObject({
    defaultView: "overview",
    refresh: 60,
    hiddenSources: [],
  });
});
it("uses searchable controls for display pickers above five options", () => {
  render(
    <TaskBoardDisplaySettings
      preferences={boardDefaults}
      update={vi.fn()}
      storage="local"
      sources={[]}
      accounts={[]}
    />,
  );
  const palette = screen.getByRole("combobox", { name: "Palette" });
  fireEvent.click(palette);
  fireEvent.change(palette, { target: { value: "" } });
  expect(within(screen.getByRole("listbox")).getAllByRole("option")).toHaveLength(PALETTES.length);
});
it("explains malformed storage and retains a failed save for this visit", () => {
  localStorage.setItem(BOARD_PREFERENCES_KEY, "{");
  function Settings() {
    const [preferences, update, storage] = useBoardPreferences();
    return (
      <TaskBoardDisplaySettings
        preferences={preferences}
        update={update}
        storage={storage}
        sources={[]}
        accounts={[]}
      />
    );
  }
  render(<Settings />);
  expect(screen.getByRole("status").textContent).toContain("could not be read");
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("Storage denied");
  });
  fireEvent.click(screen.getByRole("radio", { name: "Off" }));
  expect(screen.getByRole("radio", { name: "Off" }).getAttribute("aria-checked")).toBe("true");
  expect(screen.getByRole("status").textContent).toContain("this visit only");
});
it("honours refresh off and all three intervals, and hides polling with the page", () => {
  const hook = renderHook(useBoardCadence, {
    wrapper: ({ children }) => (
      <BoardRefreshContext.Provider value={300}>{children}</BoardRefreshContext.Provider>
    ),
  });
  expect(hook.result.current()).toBe(300000);
  hook.unmount();
  for (const seconds of [0, 30, 60]) {
    const next = renderHook(useBoardCadence, {
      wrapper: ({ children }) => (
        <BoardRefreshContext.Provider value={seconds}>{children}</BoardRefreshContext.Provider>
      ),
    });
    expect(next.result.current()).toBe(seconds ? seconds * 1000 : false);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    expect(next.result.current()).toBe(false);
    vi.restoreAllMocks();
    next.unmount();
  }
  expect(detailLevel(3 * 86400000, 3, 7)).toBe("station");
  expect(detailLevel(8 * 86400000, 3, 7)).toBe("segment");
});
it("falls back from unsupported saved values with a visible storage explanation", () => {
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ defaultView: "unknown", refresh: 7 }),
  );
  const hook = renderHook(useBoardPreferences);
  expect(hook.result.current[0]).toMatchObject({ view: "overview", refresh: 60 });
  expect(hook.result.current[2]).toBe("invalid");
});
it("uses pin order then fullest window and excludes expired readings", () => {
  const base = usageBoardData().accounts[0];
  const accounts = Array.from({ length: 5 }, (_, index) => ({
    ...base,
    id: `a${index}`,
    display_name: `Account ${index}`,
    windows: base.windows.map((window, wi) => ({
      ...window,
      percent_used: wi === 0 ? 10 : 50 + index,
      past_reset: false,
      state: "ok",
    })),
  }));
  expect(quotaAccounts(accounts, ["a2", "a0"]).map((account) => account.id)).toEqual([
    "a2",
    "a0",
    "a4",
    "a3",
    "a1",
  ]);
  const open = vi.fn();
  render(
    <TaskBoardQuotaBand
      accounts={accounts}
      preferences={{ ...boardDefaults, pinnedQuota: ["a2", "a0"] }}
      onOpen={open}
      loading={false}
      failed={false}
      retry={vi.fn()}
    />,
  );
  const slots = screen.getByRole("region", { name: "Quota" });
  expect(within(slots).getAllByRole("button")[1].textContent).toContain("Account 2");
  fireEvent.click(within(slots).getAllByRole("button")[1]);
  expect(open).toHaveBeenCalledOnce();
  cleanup();
  const update = vi.fn();
  render(
    <TaskBoardQuotaPanel
      accounts={accounts}
      preferences={{ ...boardDefaults, pinnedQuota: ["a0", "a1", "a2", "a3"] }}
      update={update}
    />,
  );
  expect(
    (screen.getByRole("button", { name: "Pin Account 4" }) as HTMLButtonElement).disabled,
  ).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Unpin Account 0" }));
  expect(update).toHaveBeenCalledWith({ pinnedQuota: ["a1", "a2", "a3"] });
  expect(
    quotaAccounts(
      [
        { ...base, state: "paused" },
        { ...base, freshness: "old" },
      ],
      [],
    ),
  ).toEqual([]);
});
it("ranks host load against its own threshold and keeps all short names in the host pane", () => {
  localStorage.setItem(BOARD_PREFERENCES_KEY, JSON.stringify({ hostAliases: { h9: "bench" } }));
  const hosts: SystemStatusHost[] = Array.from({ length: 10 }, (_, i) => ({
    host_id: `h${i}`,
    name: `workstation${i}.example.test`,
    owner: null,
    state: "online",
    since: null,
    last_snapshot: null,
    last_runner_count: 0,
    load_per_core: i,
    lines: { heavy: i === 9 ? 100 : 2, new_session: 101 },
    mem_pct: 40,
    cpu_count: 8,
  }));
  expect(rankedHosts(hosts)[0].host_id).toBe("h8");
  expect(hostReading({ ...hosts[8], state: "offline" }).load).toBeNull();
  render(<TaskBoardHostsPanel hosts={hosts} />);
  const pane = screen.getByRole("region", { name: "Hosts" });
  expect(within(pane).getAllByRole("article")).toHaveLength(10);
  expect(within(pane).getByRole("heading", { name: "bench" }).title).toBe(
    "workstation9.example.test",
  );
  expect(screen.queryByRole("button", { name: "Next page" })).toBeNull();
});
it("ignores archived session questions and shows recent near-context facts", () => {
  const task: BoardTask = {
    uid: "task",
    "omnigent.ai:source": "source",
    "omnigent.ai:sourceDisplay": {
      version: 1,
      sessions: [
        {
          id: "session",
          task: { source: "source", uid: "task" },
          role: "root",
          agentId: "agent",
          label: "Session",
          title: "Session",
          createdAt: "2026-11-01T00:00:00Z",
          lastActivityAt: "2026-11-01T00:00:00Z",
          status: "archived",
          questions: [
            { id: "a", text: "Choose A" },
            { id: "b", text: "Choose B" },
          ],
          need: "Approve the plan",
        },
      ],
    },
  };
  expect(boardAttention([task], [], new Set()).waiting).toEqual([]);
  const client = new QueryClient();
  function Fixture({ rows }: { rows: AttentionRow[] }) {
    const sidePanel = useBoardSidePanel();
    return <TaskBoardAttention rows={rows} sidePanel={sidePanel} />;
  }
  const mountRows = (rows: AttentionRow[]) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Fixture rows={rows} />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const { rerender } = render(mountRows(boardAttention([task], [], new Set()).waiting));
  expect(screen.queryByRole("link")).toBeNull();
  const oldPath = window.location.pathname;
  window.history.replaceState({}, "", "/frame/task-board");
  try {
    rerender(
      mountRows(
        boardAttention(
          [task],
          [
            {
              id: "session",
              status: "waiting",
              pending_approval_ids: ["native-q"],
              pending_elicitations: [
                { elicitation_id: "native-q", params: { message: "Native question" } },
              ],
            },
          ],
          new Set(),
        ).waiting,
      ),
    );
    const link = screen.getByRole("link", { name: /Go to request/ });
    expect(link.getAttribute("href")).toBe("/c/session?elicitation=native-q");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener");
  } finally {
    window.history.replaceState({}, "", oldPath);
  }
  const source = task["omnigent.ai:sourceDisplay"]!.sessions![0];
  task["omnigent.ai:sourceDisplay"]!.sessions = [
    { ...source, status: "running", context: 0.95, compactAt: 1 },
  ];
  const native = [{ id: "session", status: "running", updated_at: Date.now() / 1000 }];
  expect(boardAttention([task], native, new Set()).anomalies.map((row) => row.text)).toEqual([
    "Context at 95% of the compaction limit",
  ]);
  expect(boardAttention([task], native, new Set()).waiting).toEqual([]);
  const now = Date.parse("2026-11-12T04:00:00Z");
  task["omnigent.ai:sourceDisplay"]!.sessions = [
    {
      ...source,
      status: "running",
      idleSeconds: 0,
      now: "Checking results",
      tool: {
        id: "tool",
        name: "check",
        label: "Tool is running",
        startedAt: "2026-11-12T03:59:00Z",
        limitSeconds: 30,
      },
    },
  ];
  expect(boardAttention([task], [], new Set(), now).running[0]).toMatchObject({
    text: "Checking results",
    toolRunning: false,
  });
});

it("counts only open tasks waiting on the user or reporting a recent exception", () => {
  const now = Date.parse("2026-11-12T04:00:00Z");
  const fresh = "2026-11-12T03:00:00Z";
  const stale = "2026-11-11T03:00:00Z";
  const task = (
    uid: string,
    progress: BoardTask["progress"],
    progressUpdated: string,
  ): BoardTask => ({
    uid,
    progress,
    progressUpdated,
    updated: fresh,
    "omnigent.ai:source": "source",
    "omnigent.ai:waiting": { on: "user" },
    "omnigent.ai:sourceDisplay": { version: 1, state: "failed" },
  });
  const result = boardAttention(
    [
      task("open-fresh", "in-process", fresh),
      task("open-stale", "in-process", stale),
      task("completed", "completed", fresh),
      task("cancelled", "cancelled", fresh),
      task("failed", "failed", fresh),
    ],
    [],
    new Set(),
    now,
  );
  expect(result.waiting.map((row) => row.task?.uid)).toEqual(["open-fresh", "open-stale"]);
  expect(result.anomalies.map((row) => row.task?.uid)).toEqual(["open-fresh"]);
});

it("excludes unindexed prompts, closed links and unverifiable mirrors", () => {
  const prompt = (id: string, target_session_id?: string) => ({
    elicitation_id: id,
    params: { message: id, target_session_id },
  });
  const result = boardAttention(
    [
      {
        uid: "closed",
        progress: "completed",
        "omnigent.ai:source": "example",
        "omnigent.ai:workedBy": [{ session: "closed", from: "2026-11-11T04:00:00Z" }],
      },
    ],
    [
      {
        id: "closed",
        status: "idle",
        pending_approval_ids: ["closed prompt"],
        pending_elicitations: [prompt("closed prompt")],
      },
      { id: "archived", status: "idle", archived: true },
      {
        id: "parent",
        status: "idle",
        pending_approval_ids: ["archived mirror", "unknown mirror"],
        pending_elicitations: [
          prompt("archived mirror", "archived"),
          prompt("unknown mirror", "unknown"),
          prompt("new prompt"),
        ],
      },
    ],
    new Set(),
  );
  expect(result.waiting).toEqual([]);
});

it("uses a failure transition timestamp across later session and task edits", () => {
  const now = Date.parse("2026-11-12T04:00:00Z");
  const task: BoardTask = {
    uid: "old-task",
    "omnigent.ai:source": "example",
    updated: new Date(now).toISOString(),
    "omnigent.ai:sourceDisplay": {
      version: 1,
      state: "failed",
      lastActivity: new Date(now).toISOString(),
    },
  };
  const result = boardAttention(
    [task],
    [
      { id: "old", status: "failed", updated_at: now / 1000, ended_at: now / 1000 - 90_000 },
      { id: "unknown", status: "failed", updated_at: now / 1000 },
      {
        id: "recent",
        status: "failed",
        updated_at: now / 1000,
        labels: { "omnigent.last_task_error_at": String(now / 1000 - 60) },
      },
    ],
    new Set(),
    now,
  );
  expect(result.anomalies.map((row) => row.id)).toEqual(["recent:failed"]);
});

it("keeps same-brand quota accounts distinct only when both occupy a visible slot", () => {
  const base = usageBoardData().accounts[0];
  const accounts = ["Claude Code（Team）", "Claude Code (Personal)", "Codex (Work)"].map(
    (display_name, index) => ({
      ...base,
      id: `account-${index}`,
      display_name,
      windows: base.windows.map((window) => ({
        ...window,
        past_reset: false,
        state: "ok",
        percent_used: 50,
      })),
    }),
  );
  render(
    <TaskBoardQuotaBand
      accounts={accounts}
      preferences={boardDefaults}
      onOpen={vi.fn()}
      loading={false}
      failed={false}
      retry={vi.fn()}
    />,
  );
  expect(screen.getByRole("button", { name: /Claude Code.*Team/ })).toBeTruthy();
  expect(screen.getByRole("button", { name: /Claude Code.*Personal/ })).toBeTruthy();
  expect(screen.getByRole("button", { name: /Codex/ }).textContent).not.toContain("Work");
});

it("picks an online linked session over a later disconnected one for a waiting task", () => {
  const task: BoardTask = {
    uid: "task",
    title: "Waiting work",
    "omnigent.ai:source": "example",
    "omnigent.ai:waiting": { on: "user" },
    "omnigent.ai:workedBy": [
      { session: "live", from: "" },
      { session: "offline", from: "" },
    ],
  };
  const result = boardAttention(
    [task],
    [
      {
        id: "live",
        status: "idle",
        liveness: { hostId: undefined, runnerOnline: true, hostOnline: null },
      },
      {
        id: "offline",
        status: "idle",
        liveness: { hostId: undefined, runnerOnline: false, hostOnline: null },
      },
    ],
    new Set(),
  );
  expect(result.waiting[0].native?.id).toBe("live");
});

it("classifies Windows CPU-basis hosts without showing Unknown and renders vertical cards with hold explanation", () => {
  const winHost: SystemStatusHost = {
    host_id: "h-win",
    name: "win-workstation",
    owner: null,
    state: "online",
    since: null,
    last_snapshot: {
      sampled_at: "2026-11-12T04:00:00Z",
      interval_s: 60,
      machine: {
        cpu_pct: 56,
        cpu_pct_60s: 56,
        mem_used: 49,
        mem_total: 100,
        disk_used: 50,
        disk_total: 100,
        load1: null,
      },
      processes: [],
      runner_count: 1,
      sampler_cpu_ms: 5,
      monitor_rss_delta: 0,
    },
    last_runner_count: 1,
    load_per_core: null,
    cpu_count: 24,
    cpu_pct: { "10s": 52, "60s": 56 },
    level_basis: "cpu",
    level: "spare",
    cpu_lines: { heavy: 85, new_session: 95 },
    mem_pct: 49,
    gpu: { util_pct: 74, vram_used_mb: 8000, vram_total_mb: 16000 },
    queued_children: 0,
  };
  const posixHold: SystemStatusHost = {
    host_id: "h-mac",
    name: "mac-workstation",
    owner: null,
    state: "online",
    since: null,
    last_snapshot: null,
    last_runner_count: 2,
    load_per_core: 6.9,
    cpu_count: 12,
    cpu_pct: { "10s": 90, "60s": 88 },
    level_basis: "load",
    level: "new_session_hold",
    level_since: "2026-11-12T03:55:00Z",
    lines: { heavy: 4, new_session: 5 },
    mem_pct: 70,
    queued_children: 2,
  };
  const reading = hostReading(winHost);
  expect(reading.basis).toBe("cpu");
  expect(reading.cpu).toBe(56);
  expect(reading.ratio).toBeCloseTo(56 / 85, 4);
  render(<TaskBoardHostsPanel hosts={[posixHold, winHost]} />);
  const pane = screen.getByRole("region", { name: "Hosts" });
  expect(pane.querySelector(".tb-host-rail")).toBeTruthy();
  const winCard = within(pane).getByRole("heading", { name: "win-work" }).closest("article")!;
  expect(winCard.textContent).toContain("56%");
  expect(winCard.textContent).toContain("74%");
  expect(winCard.textContent).not.toContain("Unknown");
  const macCard = within(pane).getByRole("heading", { name: "mac-work" }).closest("article")!;
  expect(macCard.textContent).toContain("6.9");
  expect(macCard.textContent).toContain("New sessions paused");
  expect(macCard.textContent).toContain("if workspace queuing is enabled");
  expect(macCard.textContent).not.toContain("queue automatically");
  expect(pane.textContent).not.toContain("Load per core is checked against");
});

it("explains memory-triggered heavy_hold accurately without claiming automatic deferral or paused work", () => {
  const memHold: SystemStatusHost = {
    host_id: "h-mem",
    name: "mem-workstation",
    owner: null,
    state: "online",
    since: null,
    last_snapshot: null,
    last_runner_count: 2,
    load_per_core: 1.2,
    cpu_count: 16,
    cpu_pct: { "10s": 22, "60s": 25 },
    level_basis: "load",
    level: "heavy_hold",
    reason: "memory",
    level_since: "2026-11-12T03:58:00Z",
    lines: { heavy: 4, new_session: 5 },
    mem_pct: 94,
    queued_children: 1,
  };
  render(<TaskBoardHostsPanel hosts={[memHold]} />);
  const pane = screen.getByRole("region", { name: "Hosts" });
  const card = within(pane).getByRole("heading", { name: "mem-work" }).closest("article")!;
  expect(card.textContent).toContain("Memory");
  expect(card.textContent).toContain("agents are advised to defer new heavy runs");
  expect(card.textContent).not.toContain("wait automatically");
  expect(card.textContent).not.toContain("Heavy work paused");
});
