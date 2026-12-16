import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  boardDefaults,
  type BoardPreferenceChange,
  BOARD_PREFERENCES_KEY,
  BoardRefreshContext,
  useBoardCadence,
  useBoardPreferences,
} from "./taskBoardPreferences";
import { TaskBoardDisplaySettings } from "./TaskBoardDisplaySettings";
import { readRouteView } from "./taskBoardRouteView";
import {
  moveQuotaOrder,
  quotaAccounts,
  railEligibleAccounts,
  reorderQuotaOrder,
} from "./TaskBoardQuota";
import {
  DEFAULT_USAGE_BOARD_PREFERENCES,
  USAGE_CONTEXT_STORAGE_KEY,
} from "@/lib/usageContextPreferences";
import { TaskBoardHostRail } from "./TaskBoardHostRail";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import { hostReading, rankedHosts } from "./TaskBoardHosts";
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
function railAccounts(count: number, extra: Partial<UsageAccountView>[] = []) {
  const base = usageBoardData().accounts[0];
  return [
    ...Array.from({ length: count }, (_, index) => ({
      ...base,
      id: `a${index}`,
      display_name: `Account ${index}`,
      freshness: "fresh" as const,
      state: "ok" as const,
      windows: base.windows.map((window, wi) => ({
        ...window,
        percent_used: wi === 0 ? 10 : 50 + index,
        past_reset: false,
        state: "ok",
      })),
    })),
    ...extra.map((change, index) => ({ ...base, id: `off${index}`, ...change })),
  ] as UsageAccountView[];
}
function railHost(
  id: string,
  level: SystemStatusHost["level"],
  state = "online",
): SystemStatusHost {
  return {
    host_id: id,
    owner: null,
    name: `${id}.example.test`,
    state: state as SystemStatusHost["state"],
    since: null,
    last_snapshot: null,
    last_runner_count: 0,
    load_per_core: 0.5,
    cpu_count: 8,
    level_basis: "load",
    level,
  };
}
function Rail({
  hosts,
  accounts,
  preferences = boardDefaults,
  update = vi.fn(),
}: {
  hosts: SystemStatusHost[];
  accounts: UsageAccountView[];
  preferences?: typeof boardDefaults;
  update?: (change: BoardPreferenceChange) => boolean;
}) {
  return (
    <TaskBoardHostRail
      hosts={hosts}
      accounts={accounts}
      preferences={preferences}
      updatePreferences={update}
      hostsLoading={false}
      hostsFailed={false}
      onRetryHosts={vi.fn()}
    />
  );
}
it("sorts by the user's account order, then by fullest window, and excludes expired readings", () => {
  const accounts = railAccounts(5);
  expect(quotaAccounts(accounts, ["a2", "a0"]).map((account) => account.id)).toEqual([
    "a2",
    "a0",
    "a4",
    "a3",
    "a1",
  ]);
  const base = usageBoardData().accounts[0];
  expect(
    quotaAccounts(
      [
        { ...base, state: "paused" },
        { ...base, freshness: "old" },
      ],
      [],
    ),
  ).toEqual([]);
  // A move saves the visible order; ids with no reading now keep their saved slots.
  expect(moveQuotaOrder(["gone", "a1"], ["a1", "a0", "a2"], "a0", -1)).toEqual([
    "gone",
    "a0",
    "a1",
    "a2",
  ]);
  expect(moveQuotaOrder(["A", "B", "C"], ["B", "C"], "C", -1)).toEqual(["A", "C", "B"]);
  // At the size limit the shown accounts are kept and the last unread slots give way.
  const unread = Array.from({ length: 64 }, (_, index) => `u${index}`);
  const full = moveQuotaOrder(unread, ["x", "y"], "y", -1);
  expect(full).toHaveLength(64);
  expect(full.slice(-2)).toEqual(["y", "x"]);
  expect(full.slice(0, 62)).toEqual(unread.slice(0, 62));
  expect(moveQuotaOrder([], ["a1", "a0"], "a1", -1)).toEqual(["a1", "a0"]);
});
it("squeezes hosts and usage through one column state", () => {
  const hosts = [
    railHost("alpha", "spare"),
    railHost("bravo", "spare"),
    railHost("charlie", "heavy_hold"),
    railHost("delta", "normal", "offline"),
  ];
  const accounts = railAccounts(7, [
    {
      display_name: "Stale account",
      freshness: "old",
      state: "stale",
      windows: [{ ...usageBoardData().accounts[0].windows[0], percent_used: null, state: "stale" }],
    } as Partial<UsageAccountView>,
  ]);
  render(<Rail hosts={hosts} accounts={accounts} />);
  const hostSection = () => screen.queryByRole("region", { name: "Hosts" });
  const usage = () => screen.queryByRole("region", { name: "Usage" });
  // Folded: hosts needing a look come first; two shown; five accounts shown.
  expect(
    within(hostSection()!)
      .getAllByRole("article")
      .map((item) => item.textContent),
  ).toEqual([expect.stringContaining("charlie"), expect.stringContaining("delta")]);
  const hostToggle = screen.getByRole("button", { name: /2 more hosts/ });
  expect(hostToggle.getAttribute("aria-expanded")).toBe("false");
  expect(hostToggle.textContent).toContain("all spare");
  expect(within(usage()!).getAllByRole("listitem")).toHaveLength(5);
  const usageToggle = screen.getByRole("button", { name: /2 more accounts/ });
  expect(usageToggle.textContent).toContain("highest 51%");
  expect(usageToggle.textContent).toContain("1 without a reading");
  expect(within(usage()!).queryByText(/Stale account/)).toBeNull();
  // Unreadable toggle is accessible directly beside the default Usage list even with >5 readable accounts.
  const collapsedUnreadableFold = within(usage()!).getByRole("button", { name: "No reading 1" });
  expect(collapsedUnreadableFold.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(collapsedUnreadableFold);
  expect(collapsedUnreadableFold.getAttribute("aria-expanded")).toBe("true");
  expect(within(usage()!).getByText("Stale account")).toBeTruthy();
  expect(within(usage()!).queryByText(/expired|unavailable|paused/i)).toBeNull();
  fireEvent.click(collapsedUnreadableFold);
  expect(collapsedUnreadableFold.getAttribute("aria-expanded")).toBe("false");
  // Opening hosts removes the usage block entirely and keeps focus on the toggle.
  fireEvent.click(hostToggle);
  expect(usage()).toBeNull();
  expect(within(hostSection()!).getAllByRole("article")).toHaveLength(4);
  const foldHosts = screen.getByRole("button", { name: /Fold hosts/ });
  expect(foldHosts.getAttribute("aria-expanded")).toBe("true");
  expect(document.activeElement).toBe(foldHosts);
  fireEvent.click(foldHosts);
  expect(usage()).not.toBeNull();
  // Opening usage removes the hosts entirely; every readable account and the folded unreadable toggle show.
  fireEvent.click(screen.getByRole("button", { name: /2 more accounts/ }));
  expect(hostSection()).toBeNull();
  expect(within(usage()!).getAllByRole("listitem")).toHaveLength(7);
  expect(within(usage()!).queryByText(/Stale account/)).toBeNull();
  const unreadableFold = within(usage()!).getByRole("button", { name: "No reading 1" });
  expect(unreadableFold.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(unreadableFold);
  expect(unreadableFold.getAttribute("aria-expanded")).toBe("true");
  expect(within(usage()!).getByText("Stale account")).toBeTruthy();
  expect(within(usage()!).queryByText(/expired|unavailable|paused/i)).toBeNull();
  const foldUsage = screen.getByRole("button", { name: /Fold usage/ });
  expect(document.activeElement).toBe(foldUsage);
  fireEvent.click(foldUsage);
  expect(hostSection()).not.toBeNull();
  expect(screen.queryByRole("link")).toBeNull();
});
it("folds the column back when a refresh removes the fold that opened it", () => {
  const hosts = ["a", "b", "c"].map((id) => railHost(id, "spare"));
  const view = render(<Rail hosts={hosts} accounts={railAccounts(6)} />);
  fireEvent.click(screen.getByRole("button", { name: /1 more account/ }));
  expect(screen.queryByRole("region", { name: "Hosts" })).toBeNull();
  // One account loses its reading: five fit folded, so the hosts come back.
  view.rerender(
    <Rail
      hosts={hosts}
      accounts={railAccounts(5, [
        {
          freshness: "old",
          state: "stale",
          windows: [
            { ...usageBoardData().accounts[0].windows[0], percent_used: null, state: "stale" },
          ],
        } as Partial<UsageAccountView>,
      ])}
    />,
  );
  expect(screen.getByRole("region", { name: "Hosts" })).toBeTruthy();
  // The reading returns: the column stays folded instead of hiding the hosts again.
  view.rerender(<Rail hosts={hosts} accounts={railAccounts(6)} />);
  expect(screen.getByRole("region", { name: "Hosts" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /1 more host/ }));
  view.rerender(<Rail hosts={hosts.slice(0, 2)} accounts={railAccounts(6)} />);
  expect(screen.getByRole("region", { name: "Usage" })).toBeTruthy();
});
it("shows no fold row for two hosts and five accounts, and no usage block when usage is off", () => {
  render(
    <Rail
      hosts={[railHost("alpha", "spare"), railHost("bravo", "normal")]}
      accounts={railAccounts(5)}
    />,
  );
  expect(screen.queryByRole("button", { name: /more hosts|more accounts/ })).toBeNull();
  expect(
    within(screen.getByRole("region", { name: "Usage" })).getAllByRole("listitem"),
  ).toHaveLength(5);
  cleanup();
  render(<Rail hosts={["a", "b", "c"].map((id) => railHost(id, "spare"))} accounts={[]} />);
  expect(screen.queryByRole("region", { name: "Usage" })).toBeNull();
  const toggle = screen.getByRole("button", { name: /1 more host/ });
  expect(toggle.textContent).not.toContain("usage");
  fireEvent.click(toggle);
  expect(
    within(screen.getByRole("region", { name: "Hosts" })).getAllByRole("article"),
  ).toHaveLength(3);
});
it("reorders accounts in the block and saves the order to the board preferences", () => {
  const update = vi.fn(() => true);
  render(
    <Rail
      hosts={[railHost("alpha", "spare")]}
      accounts={railAccounts(7)}
      preferences={{ ...boardDefaults, quotaOrder: ["a1"] }}
      update={update}
    />,
  );
  const usage = screen.getByRole("region", { name: "Usage" });
  expect(within(usage).getAllByRole("listitem")[0].textContent).toContain("Account 1");
  fireEvent.click(within(usage).getByRole("button", { name: "Reorder" }));
  expect(within(usage).getAllByRole("listitem")).toHaveLength(7);
  expect(within(usage).queryByRole("button", { name: /more accounts/ })).toBeNull();
  const up = within(usage).getByRole("button", { name: "Move Account 1 up" }) as HTMLButtonElement;
  expect(up.disabled).toBe(true);
  const lastDown = within(usage).getByRole("button", {
    name: "Move Account 0 down",
  }) as HTMLButtonElement;
  expect(lastDown.disabled).toBe(true);
  fireEvent.click(within(usage).getByRole("button", { name: "Move Account 6 up" }));
  expect(update).toHaveBeenCalledWith({
    quotaOrder: ["a6", "a1", "a5", "a4", "a3", "a2", "a0"],
  });
  fireEvent.click(within(usage).getByRole("button", { name: "Done" }));
  expect(within(usage).queryByRole("button", { name: /Move / })).toBeNull();
});
it("keeps keyboard focus on the moved row at either end and reports a refused save", async () => {
  function Stateful() {
    const [preferences, setPreferences] = useState(boardDefaults);
    return (
      <TaskBoardHostRail
        hosts={[]}
        accounts={railAccounts(3)}
        preferences={preferences}
        updatePreferences={(change) => {
          setPreferences((current) => ({ ...current, ...change }) as typeof boardDefaults);
          return true;
        }}
        saveFailed
        hostsLoading={false}
        hostsFailed={false}
        onRetryHosts={vi.fn()}
      />
    );
  }
  render(<Stateful />);
  const usage = screen.getByRole("region", { name: "Usage" });
  expect(within(usage).getByRole("status").textContent).toContain("could not save");
  fireEvent.click(within(usage).getByRole("button", { name: "Reorder" }));
  fireEvent.click(within(usage).getByRole("button", { name: "Move Account 1 up" }));
  await waitFor(() =>
    expect(document.activeElement).toBe(
      within(usage).getByRole("button", { name: "Move Account 1 down" }),
    ),
  );
  expect(within(usage).getAllByRole("listitem")[0].textContent).toContain("Account 1");
});
it("migrates pinned accounts into the account order and clears them on the next save", () => {
  localStorage.setItem(
    BOARD_PREFERENCES_KEY,
    JSON.stringify({ pinnedQuota: ["x", "y"], quotaOrder: ["y", "z"] }),
  );
  const hook = renderHook(useBoardPreferences);
  expect(hook.result.current[0].quotaOrder).toEqual(["x", "y", "z"]);
  act(() => {
    hook.result.current[1]({ quotaOrder: ["z", "y", "x"] });
  });
  const stored = JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY)!);
  expect(stored.quotaOrder).toEqual(["z", "y", "x"]);
  expect(stored.pinnedQuota).toEqual([]);
  expect(hook.result.current[0].quotaOrder).toEqual(["z", "y", "x"]);
});
it("orders usage accounts in the display settings with the same list", () => {
  const update = vi.fn(() => true);
  render(
    <TaskBoardDisplaySettings
      preferences={{ ...boardDefaults, quotaOrder: ["a2"] }}
      update={update}
      storage="local"
      sources={[]}
      accounts={railAccounts(3)}
    />,
  );
  const usage = screen.getByRole("list", { name: "Account order" });
  expect(within(usage).getAllByRole("listitem")[0].textContent).toContain("Account 2");
  fireEvent.click(within(usage).getByRole("button", { name: "Move Account 1 up" }));
  expect(update).toHaveBeenCalledWith({ quotaOrder: ["a1", "a2", "a0"] });
});
function mockVerticalQuotaGeometry(list: HTMLElement) {
  const rect = (top: number, height = 40, width = 280) =>
    ({
      x: 0,
      y: top,
      top,
      right: width,
      bottom: top + height,
      left: 0,
      width,
      height,
      toJSON: () => ({}),
    }) as DOMRect;
  const rows = within(list).getAllByRole("listitem");
  const handles = within(list).queryAllByRole("button", { name: /^Drag .* to reorder$/ });
  rows.forEach((row, index) => {
    vi.spyOn(row, "getBoundingClientRect").mockReturnValue(rect(index * 48, 40, 280));
  });
  handles.forEach((handle, index) => {
    vi.spyOn(handle, "getBoundingClientRect").mockReturnValue(rect(index * 48 + 3, 34, 28));
  });
  vi.spyOn(list, "getBoundingClientRect").mockReturnValue(rect(0, rows.length * 48, 280));
  return { rows, handles };
}
/** Stock `@dnd-kit/core` pointer sensors hold a 50ms document click guard after drag end. */
const waitForDragClickGuard = () =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, 70);
  });
it("reorders quota order across multiple slots while preserving unread slots and limit", () => {
  expect(reorderQuotaOrder(["gone", "a1"], ["a1", "a0", "a2", "a3"], "a3", "a1")).toEqual([
    "gone",
    "a3",
    "a1",
    "a0",
    "a2",
  ]);
  expect(reorderQuotaOrder(["A", "B", "C", "D"], ["B", "C", "D"], "B", "D")).toEqual([
    "A",
    "C",
    "D",
    "B",
  ]);
  expect(reorderQuotaOrder([], ["a1", "a0"], "a1", "a1")).toEqual(["a1", "a0"]);
  expect(reorderQuotaOrder([], ["a1", "a0"], "missing", "a0")).toEqual(["a1", "a0"]);
  const unread = Array.from({ length: 64 }, (_, index) => `u${index}`);
  const full = reorderQuotaOrder(unread, ["x", "y", "z"], "z", "x");
  expect(full).toHaveLength(64);
  expect(full.slice(-3)).toEqual(["z", "x", "y"]);
  expect(full.slice(0, 61)).toEqual(unread.slice(0, 61));
});
it("supports mouse, touch long-press, swipe cancel, and keyboard drag in the rail reorder mode", async () => {
  try {
    const update = vi.fn(() => true);
    render(
      <Rail
        hosts={[railHost("alpha", "spare")]}
        accounts={railAccounts(4)}
        preferences={{ ...boardDefaults, quotaOrder: ["a3", "a2", "a1", "a0"] }}
        update={update}
      />,
    );
    const usage = screen.getByRole("region", { name: "Usage" });
    expect(within(usage).queryByRole("button", { name: /^Drag .* to reorder$/ })).toBeNull();
    fireEvent.click(within(usage).getByRole("button", { name: "Reorder" }));
    const list = within(usage).getByRole("list");
    const { handles } = mockVerticalQuotaGeometry(list);
    expect(handles).toHaveLength(4);

    // Mouse drag row 3 (a0) to row 0 (a3).
    fireEvent.mouseDown(handles[3]!, { button: 0, buttons: 1, clientX: 14, clientY: 164 });
    fireEvent.mouseMove(document, { clientX: 14, clientY: 158 });
    fireEvent.mouseMove(document, { clientX: 14, clientY: 20 });
    fireEvent.mouseUp(document, { clientX: 14, clientY: 20 });
    await waitFor(() =>
      expect(update).toHaveBeenCalledWith({ quotaOrder: ["a0", "a3", "a2", "a1"] }),
    );
    update.mockClear();

    // Touch long-press drag: TouchSensor binds move/end on the activator handle itself.
    const touch = (y: number) => ({ identifier: 1, clientX: 14, clientY: y });
    fireEvent.touchStart(handles[2]!, { touches: [touch(116)], changedTouches: [touch(116)] });
    await waitFor(() => expect(handles[2]).toHaveAttribute("aria-pressed", "true"), {
      timeout: 1000,
    });
    fireEvent.touchMove(handles[2]!, { touches: [touch(68)], changedTouches: [touch(68)] });
    fireEvent.touchMove(handles[2]!, { touches: [touch(20)], changedTouches: [touch(20)] });
    fireEvent.touchEnd(handles[2]!, { changedTouches: [touch(20)], touches: [] });
    await waitFor(() =>
      expect(update).toHaveBeenCalledWith({ quotaOrder: ["a1", "a3", "a2", "a0"] }),
    );
    update.mockClear();

    // Quick touch swipe (>8px before 250ms) cancels instead of reordering.
    fireEvent.touchStart(handles[1]!, { touches: [touch(68)], changedTouches: [touch(68)] });
    fireEvent.touchMove(handles[1]!, { touches: [touch(48)], changedTouches: [touch(48)] });
    fireEvent.touchEnd(handles[1]!, { changedTouches: [touch(48)], touches: [] });
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 280);
    });
    expect(update).not.toHaveBeenCalled();

    // Keyboard drag on the handle moves the item and persists on drop.
    handles[0]!.focus();
    fireEvent.keyDown(handles[0]!, { key: " ", code: "Space" });
    await waitFor(() => expect(handles[0]).toHaveAttribute("aria-pressed", "true"));
    fireEvent.keyDown(handles[0]!, { key: "ArrowDown", code: "ArrowDown" });
    fireEvent.keyDown(handles[0]!, { key: " ", code: "Space" });
    await waitFor(() =>
      expect(update).toHaveBeenCalledWith({ quotaOrder: ["a2", "a3", "a1", "a0"] }),
    );

    fireEvent.click(within(usage).getByRole("button", { name: "Done" }));
    expect(within(usage).queryByRole("button", { name: /^Drag .* to reorder$/ })).toBeNull();
  } finally {
    await waitForDragClickGuard();
  }
});
it("supports mouse and touch drag in display settings account order and omits dead handles", async () => {
  try {
    const update = vi.fn(() => true);
    const { rerender } = render(
      <TaskBoardDisplaySettings
        preferences={{ ...boardDefaults, quotaOrder: ["a2", "a1", "a0"] }}
        update={update}
        storage="local"
        sources={[]}
        accounts={railAccounts(3)}
      />,
    );
    const orderList = screen.getByRole("list", { name: "Account order" });
    const { handles } = mockVerticalQuotaGeometry(orderList);
    expect(handles).toHaveLength(3);

    fireEvent.mouseDown(handles[2]!, { button: 0, buttons: 1, clientX: 14, clientY: 116 });
    fireEvent.mouseMove(document, { clientX: 14, clientY: 110 });
    fireEvent.mouseMove(document, { clientX: 14, clientY: 20 });
    fireEvent.mouseUp(document, { clientX: 14, clientY: 20 });
    await waitFor(() => expect(update).toHaveBeenCalledWith({ quotaOrder: ["a0", "a2", "a1"] }));
    update.mockClear();

    const touch = (y: number) => ({ identifier: 2, clientX: 14, clientY: y });
    fireEvent.touchStart(handles[1]!, { touches: [touch(68)], changedTouches: [touch(68)] });
    await waitFor(() => expect(handles[1]).toHaveAttribute("aria-pressed", "true"), {
      timeout: 1000,
    });
    fireEvent.touchMove(handles[1]!, { touches: [touch(20)], changedTouches: [touch(20)] });
    fireEvent.touchEnd(handles[1]!, { changedTouches: [touch(20)], touches: [] });
    await waitFor(() => expect(update).toHaveBeenCalledWith({ quotaOrder: ["a1", "a2", "a0"] }));

    rerender(
      <TaskBoardDisplaySettings
        preferences={boardDefaults}
        update={update}
        storage="local"
        sources={[]}
        accounts={railAccounts(1)}
      />,
    );
    expect(screen.queryByRole("button", { name: /^Drag .* to reorder$/ })).toBeNull();
  } finally {
    await waitForDragClickGuard();
  }
});
it("cancels an active drag when visible accounts drop to one without writing stale order or swallowing clicks", async () => {
  try {
    const update = vi.fn(() => true);
    const unrelatedClick = vi.fn();
    function Harness({ count }: { count: number }) {
      return (
        <div>
          <TaskBoardDisplaySettings
            preferences={{ ...boardDefaults, quotaOrder: ["a2", "a1", "a0"] }}
            update={update}
            storage="local"
            sources={[]}
            accounts={railAccounts(count)}
          />
          <button type="button" onClick={unrelatedClick}>
            Unrelated action
          </button>
        </div>
      );
    }
    const { rerender } = render(<Harness count={3} />);
    const orderList = screen.getByRole("list", { name: "Account order" });
    const { handles } = mockVerticalQuotaGeometry(orderList);
    expect(handles).toHaveLength(3);

    fireEvent.mouseDown(handles[2]!, { button: 0, buttons: 1, clientX: 14, clientY: 116 });
    fireEvent.mouseMove(document, { buttons: 1, clientX: 14, clientY: 110 });
    fireEvent.mouseMove(document, { buttons: 1, clientX: 14, clientY: 20 });
    await waitFor(() => expect(handles[2]).toHaveAttribute("aria-pressed", "true"));

    rerender(<Harness count={1} />);
    expect(screen.queryByRole("button", { name: /^Drag .* to reorder$/ })).toBeNull();

    fireEvent.mouseUp(document, { clientX: 14, clientY: 20 });
    // Stock MouseSensor detaches its 50ms document click guard via timer on drag end.
    await waitForDragClickGuard();
    fireEvent.click(screen.getByRole("button", { name: "Unrelated action" }));
    expect(update).not.toHaveBeenCalled();
    expect(unrelatedClick).toHaveBeenCalledOnce();
  } finally {
    await waitForDragClickGuard();
  }
});
it("ignores stale drop when visible accounts drop to one during keyboard drag", async () => {
  const update = vi.fn(() => true);
  const unrelatedClick = vi.fn();
  function Harness({ count }: { count: number }) {
    return (
      <div>
        <TaskBoardDisplaySettings
          preferences={{ ...boardDefaults, quotaOrder: ["a2", "a1", "a0"] }}
          update={update}
          storage="local"
          sources={[]}
          accounts={railAccounts(count)}
        />
        <button type="button" onClick={unrelatedClick}>
          Unrelated action
        </button>
      </div>
    );
  }
  const { rerender } = render(<Harness count={3} />);
  const orderList = screen.getByRole("list", { name: "Account order" });
  const { handles } = mockVerticalQuotaGeometry(orderList);
  expect(handles).toHaveLength(3);

  handles[0]!.focus();
  fireEvent.keyDown(handles[0]!, { key: " ", code: "Space" });
  await waitFor(() => expect(handles[0]).toHaveAttribute("aria-pressed", "true"));
  // Allow stock KeyboardSensor's deferred document keydown listener to attach before ArrowDown.
  await new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });
  fireEvent.keyDown(handles[0]!, { key: "ArrowDown", code: "ArrowDown" });

  rerender(<Harness count={1} />);
  expect(screen.queryByRole("button", { name: /^Drag .* to reorder$/ })).toBeNull();

  fireEvent.keyDown(document, { key: " ", code: "Space" });
  const unrelated = screen.getByRole("button", { name: "Unrelated action" });
  expect(fireEvent.keyDown(unrelated, { key: "Enter", code: "Enter" })).toBe(true);
  fireEvent.click(unrelated);
  expect(update).not.toHaveBeenCalled();
  expect(unrelatedClick).toHaveBeenCalledOnce();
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
  render(
    <TaskBoardHostRail
      hosts={hosts}
      accounts={[]}
      preferences={{ ...boardDefaults, hostAliases: { h9: "bench" } }}
      hostsLoading={false}
      hostsFailed={false}
      onRetryHosts={vi.fn()}
      updatePreferences={vi.fn()}
    />,
  );
  const pane = screen.getByRole("region", { name: "Hosts" });
  expect(within(pane).getAllByRole("article")).toHaveLength(2);
  fireEvent.click(within(pane).getByRole("button", { name: /8 more hosts/i }));
  expect(within(pane).getAllByRole("article")).toHaveLength(10);
  expect(within(pane).getByText("bench", { exact: true }).title).toBe("workstation9.example.test");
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
  expect(result.waiting).toEqual([]);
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

it("picks an online linked session over a later disconnected one for an active prompt", () => {
  const task: BoardTask = {
    uid: "task",
    title: "Waiting work",
    "omnigent.ai:source": "example",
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
        pending_approval_ids: ["req-1"],
        pending_elicitations: [{ elicitation_id: "req-1", params: { message: "Approve?" } }],
        hostObservation: { hostId: undefined, runnerOnline: true, hostOnline: null },
      },
      {
        id: "offline",
        status: "idle",
        hostObservation: { hostId: undefined, runnerOnline: false, hostOnline: null },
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
  render(
    <TaskBoardHostRail
      hosts={[posixHold, winHost]}
      accounts={[]}
      preferences={boardDefaults}
      hostsLoading={false}
      hostsFailed={false}
      onRetryHosts={vi.fn()}
      updatePreferences={vi.fn()}
    />,
  );
  const pane = screen.getByRole("region", { name: "Hosts" });
  const winCard = within(pane).getByText("win-work", { exact: true }).closest("article")!;
  expect(winCard.textContent).toContain("56%");
  expect(winCard.textContent).toContain("74%");
  expect(winCard.textContent).not.toContain("Unknown");
  const macCard = within(pane).getByText("mac-work", { exact: true }).closest("article")!;
  expect(macCard.textContent).toContain("6.9");
  expect(macCard.textContent).toContain("New-session hold");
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
  render(
    <TaskBoardHostRail
      hosts={[memHold]}
      accounts={[]}
      preferences={boardDefaults}
      hostsLoading={false}
      hostsFailed={false}
      onRetryHosts={vi.fn()}
      updatePreferences={vi.fn()}
    />,
  );
  const pane = screen.getByRole("region", { name: "Hosts" });
  const card = within(pane).getByText("mem-work", { exact: true }).closest("article")!;
  expect(card.textContent).toContain("Memory");
  expect(card.textContent).toContain("Heavy advisory");
  expect(card.textContent).not.toContain("wait automatically");
  expect(card.textContent).not.toContain("Heavy work paused");
});

it("honours Usage board hidden switches, omits windowless/disabled accounts, and folds unreadable names without reasons", () => {
  localStorage.setItem(
    USAGE_CONTEXT_STORAGE_KEY,
    JSON.stringify({
      version: 6,
      showProviderUsageLimits: true,
      overrides: {},
      lastProviderUsageLimits: {},
      board: {
        enabled: true,
        density: "std",
        bands: [],
        windows: {},
        renewals: {},
        hidden: ["hidden-fresh", "hidden-stale"],
      },
    }),
  );
  const base = usageBoardData().accounts[0];
  const freshWin = [{ ...base.windows[0], percent_used: 45, past_reset: false, state: "ok" }];
  const staleWin = [{ ...base.windows[0], percent_used: null, past_reset: false, state: "stale" }];
  const accounts: UsageAccountView[] = [
    {
      ...base,
      id: "live-1",
      display_name: "Visible Live",
      freshness: "fresh",
      state: "ok",
      windows: freshWin,
    },
    {
      ...base,
      id: "hidden-fresh",
      display_name: "Hidden Live",
      freshness: "fresh",
      state: "ok",
      windows: freshWin,
    },
    {
      ...base,
      id: "hidden-stale",
      display_name: "Hidden Stale",
      freshness: "old",
      state: "stale",
      windows: staleWin,
    },
    {
      ...base,
      id: "cost-only",
      display_name: "Gateway · List cost",
      freshness: "old",
      state: "ok",
      windows: [],
    },
    {
      ...base,
      id: "disabled-silent",
      display_name: "Silent Account",
      freshness: "old",
      state: "disabled",
      reason: "silent_account",
      windows: staleWin,
    },
    {
      ...base,
      id: "stale-1",
      display_name: "RollDek",
      freshness: "old",
      state: "stale",
      windows: staleWin,
    },
    {
      ...base,
      id: "paused-1",
      display_name: "Cline Pass",
      freshness: "old",
      state: "paused",
      quota_source_rejection: { last_valid_at: null, reason: "Account balance depleted" },
      windows: staleWin,
    },
  ];

  expect(railEligibleAccounts(accounts, DEFAULT_USAGE_BOARD_PREFERENCES).map((a) => a.id)).toEqual([
    "live-1",
    "hidden-fresh",
    "hidden-stale",
    "stale-1",
    "paused-1",
  ]);

  render(<Rail hosts={[]} accounts={accounts} />);
  const usage = screen.getByRole("region", { name: "Usage" });
  expect(within(usage).getAllByRole("listitem")).toHaveLength(1);
  expect(within(usage).getByText("Visible Live")).toBeTruthy();
  expect(within(usage).queryByText("Hidden Live")).toBeNull();
  expect(within(usage).queryByText("Hidden Stale")).toBeNull();
  expect(within(usage).queryByText("Gateway · List cost")).toBeNull();
  expect(within(usage).queryByText("Silent Account")).toBeNull();

  const toggle = within(usage).getByRole("button", { name: "No reading 2" });
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  expect(within(usage).queryByText("RollDek")).toBeNull();
  expect(within(usage).queryByText("Cline Pass")).toBeNull();

  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(within(usage).getByText("RollDek")).toBeTruthy();
  expect(within(usage).getByText("Cline Pass")).toBeTruthy();
  expect(within(usage).queryByText(/expired|unavailable|paused|depleted/i)).toBeNull();
  expect(within(usage).getAllByRole("listitem")).toHaveLength(1);

  cleanup();
  render(
    <TaskBoardDisplaySettings
      preferences={boardDefaults}
      update={vi.fn()}
      storage="local"
      sources={[]}
      accounts={accounts}
    />,
  );
  const orderList = screen.getByRole("list", { name: "Account order" });
  expect(within(orderList).getByText("Visible Live")).toBeTruthy();
  expect(within(orderList).queryByText("Hidden Live")).toBeNull();
  expect(within(orderList).queryByText("Silent Account")).toBeNull();

  localStorage.setItem(
    USAGE_CONTEXT_STORAGE_KEY,
    JSON.stringify({
      version: 6,
      showProviderUsageLimits: true,
      overrides: {},
      lastProviderUsageLimits: {},
      board: {
        enabled: true,
        density: "std",
        bands: [],
        windows: {},
        renewals: {},
        hidden: ["hidden-only"],
      },
    }),
  );
  cleanup();
  render(
    <Rail
      hosts={[]}
      accounts={[
        {
          ...base,
          id: "hidden-only",
          display_name: "Hidden Only",
          freshness: "fresh",
          state: "ok",
          windows: freshWin,
        },
        {
          ...base,
          id: "cost-only-2",
          display_name: "Cost Only",
          freshness: "old",
          state: "ok",
          windows: [],
        },
        {
          ...base,
          id: "disabled-2",
          display_name: "Disabled Only",
          freshness: "old",
          state: "disabled",
          windows: staleWin,
        },
      ]}
    />,
  );
  expect(screen.queryByRole("region", { name: "Usage" })).toBeNull();
});
