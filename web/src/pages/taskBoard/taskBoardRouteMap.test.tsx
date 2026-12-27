import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { RouteMap, RouteHubContext, useRouteHubPanel } from "./TaskBoardRouteMap";
import { useBoardSidePanel } from "./SidePanel";
import type { ReactNode } from "react";
import type { BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { DAY } from "./taskBoardRouteData";
import { ROUTE_VIEW_KEY } from "./taskBoardRouteView";
import { BOARD_PREFERENCES_KEY } from "./taskBoardPreferences";

const now = Date.parse("2026-11-06T13:00:00Z");
const stored = () => JSON.parse(localStorage.getItem(BOARD_PREFERENCES_KEY) ?? "{}");
beforeEach(() => {
  localStorage.clear();
  vi.spyOn(Date, "now").mockReturnValue(now);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
const card = (uid: string, group: string, extra: Partial<BoardTask> = {}): BoardTask => ({
  uid,
  title: `Card ${uid}`,
  progress: "needs-action",
  created: "2026-10-01T00:00:00Z",
  updated: "2026-10-01T00:00:00Z",
  "omnigent.ai:source": group.startsWith("quiet") ? "archive" : "work",
  "omnigent.ai:group": { id: group, name: `Group ${group}` },
  ...extra,
});
function WithHubPanel({ children }: { children: ReactNode }) {
  const panel = useRouteHubPanel(useBoardSidePanel());
  return (
    <RouteHubContext.Provider value={panel}>
      {children}
      {panel.active && <div ref={panel.setOutlet} />}
    </RouteHubContext.Provider>
  );
}
function board(
  tasks: BoardTask[],
  path = "/",
  settings: {
    sessions?: BoardSession[];
    mode?: "time" | "order";
    now?: number;
    allTasks?: BoardTask[];
  } = {},
) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <WithHubPanel>
          <RouteMap
            now={settings.now ?? now}
            sessions={settings.sessions ?? []}
            tasks={tasks}
            allTasks={settings.allTasks}
            sources={[
              { id: "work", name: "Work", source: null },
              { id: "archive", name: "Archive", source: null },
            ]}
            aliases={{}}
            mode={settings.mode ?? "order"}
            onMode={() => {}}
            focus={[]}
            onFocus={() => {}}
            onSelect={() => {}}
            scheduled={[]}
          />
        </WithHubPanel>
      </MemoryRouter>
    </QueryClientProvider>
  );
}
const live = {
  progress: "in-process" as const,
  "omnigent.ai:workedBy": [{ session: "s", from: "2026-11-06" }],
};
const tasks = [
  card("1", "busy", live),
  card("2", "busy"),
  card("3", "recent", { updated: new Date(now - DAY).toISOString() }),
  card("4", "stale"),
  card("5", "quiet-a"),
];

it("keeps every open group in both scopes and adds only in-window closed tasks in All", () => {
  localStorage.setItem(ROUTE_VIEW_KEY, JSON.stringify({ scope: "attention" }));
  render(
    board([
      ...tasks,
      card("in-window", "closed-recent", {
        progress: "completed",
        progressUpdated: new Date(now).toISOString(),
      }),
      card("out-of-window", "closed-old", {
        progress: "completed",
        progressUpdated: new Date(now - 2 * DAY).toISOString(),
        updated: new Date(now).toISOString(),
      }),
    ]),
  );
  expect(screen.getByRole("radio", { name: "Unfinished", checked: true })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group busy" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group recent" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Group closed-recent" })).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: "All" }));
  expect(stored().routeScope).toBe("all");
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Group closed-recent" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Group closed-old" })).toBeNull();
});

it("persists and removes a group pin in place", () => {
  render(board(tasks));
  fireEvent.click(screen.getByRole("button", { name: "Keep in view" }));
  const panel = screen.getByRole("region", { name: "Keep in view" });
  const search = within(panel).getByPlaceholderText("Search a task or group; Enter pins the first");
  fireEvent.change(search, { target: { value: "Group stale" } });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(stored().pins.groups).toEqual([JSON.stringify(["work", "stale"])]);
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
  fireEvent.click(within(panel).getByRole("checkbox", { checked: true }));
  expect(stored().pins.groups).toEqual([]);
  expect(screen.getByRole("heading", { name: "Group stale" })).toBeTruthy();
});

it("keeps an unfinished group visible before ten more recent closed-only groups", () => {
  const open = Array.from({ length: 30 }, (_, index) =>
    card(`open-${index}`, "shelved", { progress: "in-process" }),
  );
  const closed = Array.from({ length: 10 }, (_, index) =>
    card(`closed-${index}`, `closed-${index}`, {
      progress: "completed",
      progressUpdated: new Date(now).toISOString(),
      updated: new Date(now).toISOString(),
    }),
  );
  render(board([...closed, ...open]));
  expect(screen.getByRole("heading", { name: "Group shelved" })).toBeTruthy();
  fireEvent.click(screen.getByRole("radio", { name: "All" }));
  expect(screen.getByRole("heading", { name: "Group shelved" })).toBeTruthy();
});

it("keeps a pinned queued task as a station in a crowded open group", () => {
  const queued = Array.from({ length: 30 }, (_, index) => card(`queued-${index}`, "crowded"));
  localStorage.setItem(
    ROUTE_VIEW_KEY,
    JSON.stringify({
      pins: { tasks: [JSON.stringify(["work", "queued-15"])] },
    }),
  );
  const { container } = render(board(queued));
  expect(container.querySelector('.rt-stop[data-route-task="queued-15"]')).toBeTruthy();
});

it("starts with compact rows and keeps the taller final rows once chosen", () => {
  const view = render(board(tasks));
  const lane = () =>
    view.container.querySelector<HTMLElement>(".rt-lane:not(.rt-source):not(.quiet)")!.style.height;
  expect(lane()).toBe("80px");
  fireEvent.click(screen.getByRole("button", { name: "Taller rows" }));
  expect(lane()).toBe("136px");
  expect(stored().routeRows).toBe("final");
});

it("animates flow only on live rows and caps it", () => {
  // Twenty live rows over two projects: more running segments than the cap.
  const busy = Array.from({ length: 20 }, (_, index) => {
    const source = { "omnigent.ai:source": index % 2 ? "archive" : "work" };
    return [
      card(`a${index}`, `g${index}`, { ...live, ...source }),
      card(`b${index}`, `g${index}`, { progress: "in-process", ...source }),
    ];
  }).flat();
  localStorage.setItem(ROUTE_VIEW_KEY, JSON.stringify({ scope: "all", rows: "compact" }));
  const view = render(board(busy));
  const flows = view.container.querySelectorAll(".rt-flow").length;
  expect(view.container.querySelectorAll(".rt-stop .rt-running")).toHaveLength(20);
  expect(flows).toBe(12);
  expect(view.container.querySelectorAll(".rt-symbol.rt-held").length).toBeGreaterThan(0);
});

it("stops showing motion when the linked session stops before its work span closes", () => {
  const workingTasks = [card("working", "main", live), card("later", "main", live)];
  const view = render(board(workingTasks));
  expect(view.container.querySelector(".rt-flow")).not.toBeNull();
  view.rerender(
    board(workingTasks, "/", {
      sessions: [{ id: "s", status: "idle", liveness: "stopped" } as BoardSession],
    }),
  );
  expect(view.container.querySelector(".rt-flow")).toBeNull();
  expect(view.container.querySelectorAll(".rt-stop .rt-symbol.rt-stopped")).toHaveLength(2);
});

it("tracks the clock in the default window and preserves manual windows", () => {
  const view = render(board(tasks, "/", { mode: "time" }));
  const bounds = () =>
    Array.from(view.container.querySelectorAll(".rt-grip"), (e) =>
      Number(e.getAttribute("aria-valuenow")),
    );
  const later = now + 3600000;
  view.rerender(board(tasks, "/", { mode: "time", now: later }));
  expect(bounds()).toEqual([later - DAY, later + DAY / 2]);
  fireEvent.click(screen.getByRole("button", { name: "24h" }));
  const manual = bounds();
  expect(manual[1] - manual[0]).toBe(DAY);
  view.rerender(board(tasks, "/", { mode: "time", now: later + 3600000 }));
  expect(bounds()).toEqual(manual);
});

it.each(["auth", "dependency"])(
  "only attributes a real dependency wait when waiting on %s",
  async (on) => {
    const linked = [
      card("root", "main", live),
      card("end", "other", {
        progress: "in-process",
        "omnigent.ai:waiting": { on },
        relatedTo: { root: { relation: { "omnigent.ai:depends-on": true } } },
      }),
    ];
    const view = render(board(linked));
    fireEvent.click(view.container.querySelector(".rt-edge-hit")!);
    const dialog = await screen.findByRole("dialog", { name: "About this connection" });
    expect(dialog).toHaveTextContent(
      on === "dependency" ? "Card end is waiting for Card root" : "Card end depends on Card root",
    );
  },
);

it.each(["missing", "hidden"])(
  "does not name a sole blocker when a second prerequisite is %s",
  async (scope) => {
    const root = card("root", "main", live);
    const end = card("end", "other", {
      "omnigent.ai:waiting": { on: "dependency" },
      relatedTo: {
        root: { relation: { "omnigent.ai:depends-on": true } },
        ...(scope === "missing"
          ? { missing: { relation: { "omnigent.ai:depends-on": true } } }
          : {}),
      },
    });
    const hidden = card("elsewhere", "quiet", {
      "omnigent.ai:sourceDisplay": {
        version: 1,
        relations: [
          {
            id: "also",
            from: { source: "archive", uid: "elsewhere" },
            to: { source: "work", uid: "end" },
            kind: "dependency",
          },
        ],
      } as BoardTask["omnigent.ai:sourceDisplay"],
    });
    const view = render(
      board([root, end], "/", { allTasks: scope === "hidden" ? [root, end, hidden] : undefined }),
    );
    fireEvent.click(view.container.querySelector(".rt-edge-hit")!);
    const dialog = await screen.findByRole("dialog", { name: "About this connection" });
    expect(dialog).toHaveTextContent("Card end depends on Card root");
    expect(dialog).not.toHaveTextContent("elsewhere");
  },
);

it("keeps each expanded child clickable where vertical links overlap", async () => {
  const linked = [
    card("parent", "root", live),
    ...Array.from({ length: 8 }, (_, i) =>
      card("child-" + i, "group-" + i, {
        ...live,
        relatedTo: { parent: { relation: { parent: true } } },
      }),
    ),
  ];
  const view = render(board(linked));
  fireEvent.click(screen.getByRole("button", { name: "8 child tasks" }));
  await screen.findByRole("region", { name: "Child tasks" });
  const paths = Array.from(view.container.querySelectorAll(".rt-edge-hit"));
  expect(paths).toHaveLength(8);
  const segments = paths.map((path) =>
    path
      .getAttribute("d")!
      .match(/-?[\d.]+/g)!
      .map(Number),
  );
  // SVG hit testing selects the last path covering a point. Check the count at each destination.
  const markers = view.container.querySelectorAll(".rt-hub-edge circle");
  expect(markers).toHaveLength(8);
  for (const marker of markers) {
    const y = Number(marker.getAttribute("cy"));
    const hit = segments
      .filter(([, start, , end]) => y >= Math.min(start, end) && y <= Math.max(start, end))
      .at(-1)!;
    expect(Math.abs(hit[3] - y)).toBeLessThan(40);
  }
});

it("draws only the two ends of a long link until it is focused, and explains both ends on activation", async () => {
  const linked = [
    card("root", "main", { updated: new Date(now - 22 * 3600000).toISOString() }),
    card("end", "review", {
      updated: new Date(now).toISOString(),
      relatedTo: { root: { relation: { parent: true } } },
    }),
  ];
  const view = render(board(linked, "/", { mode: "time" }));
  const outgoing = view.container.querySelector<SVGPathElement>('[data-ray="out"]')!;
  const incoming = view.container.querySelector<SVGPathElement>('[data-ray="in"]')!;
  expect(outgoing).toBeInTheDocument();
  expect(incoming).toBeInTheDocument();
  expect(view.container.querySelector(".rt-connection.active")).toBeNull();
  fireEvent.focus(outgoing);
  const selected = view.container.querySelector(".rt-connection.active")!;
  expect(selected.getAttribute("d")).not.toEqual(outgoing.getAttribute("d"));
  fireEvent.keyDown(incoming, { key: "Enter" });
  const dialog = await screen.findByRole("dialog", { name: "About this connection" });
  expect(within(dialog).getByRole("button", { name: "Card root" })).toBeVisible();
  expect(within(dialog).getByRole("button", { name: "Card end" })).toBeVisible();
  expect(view.container.querySelector(".rt-panel")).toBeNull();
});

it("counts open cross-series children once without hiding dependencies or completed children", async () => {
  const parent = card("parent", "root", live);
  const child = (uid: string, group: string, extra: Partial<BoardTask> = {}) =>
    card(uid, group, { ...live, relatedTo: { parent: { relation: { parent: true } } }, ...extra });
  const seven = Array.from({ length: 7 }, (_, i) => child("child-" + i, "work-" + i));
  const initial = [
    parent,
    ...seven,
    child("same", "root"),
    child("done", "archive", {
      progress: "completed",
      progressUpdated: new Date(now).toISOString(),
    }),
    child("dependency", "blocked", {
      relatedTo: { parent: { relation: { "omnigent.ai:depends-on": true } } },
    }),
  ];
  const view = render(board(initial));
  expect(view.container.querySelector(".rt-hub-badge")).toBeNull();
  view.rerender(board([...initial, child("eighth", "work-0")]));
  const badge = screen.getByRole("button", { name: "8 child tasks" });
  expect(badge).toHaveTextContent("8");
  expect(view.container.querySelector(".rt-hub-edge")).toBeNull();
  fireEvent.focus(badge);
  expect(view.container.querySelector(".rt-hub-edge")).toBeInTheDocument();
  fireEvent.click(badge);
  expect(await screen.findByRole("region", { name: "Child tasks" })).toHaveTextContent(
    "Card child-0",
  );
  expect(screen.getByRole("region", { name: "Child tasks" }).querySelectorAll("ul")).toHaveLength(
    1,
  );
  const grouped = [parent, card("neighbor", "root", live), ...seven, child("eighth", "work-0")];
  view.rerender(board(grouped, "/", { mode: "time" }));
  expect(view.container.querySelector(".rt-capsule")).toBeVisible();
  expect(screen.getByRole("button", { name: "8 child tasks" })).toBeVisible();
  expect(view.container.querySelectorAll(".rt-rays")).toHaveLength(0);
});

it("dims the map for a connector only once the pointer rests on it", () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const linked = [
    card("x", "busy", { ...live, relatedTo: { y: { relation: { parent: true } } } }),
    card("y", "recent", { updated: new Date(now - DAY).toISOString() }),
  ];
  const view = render(board(linked));
  const edge = view.container.querySelector(".rt-edge-hit")!;
  fireEvent.mouseEnter(edge);
  fireEvent.mouseLeave(edge);
  act(() => vi.advanceTimersByTime(200));
  expect(view.container.querySelector(".rt-edge-hover")).toBeNull();
  fireEvent.mouseEnter(edge);
  act(() => vi.advanceTimersByTime(200));
  expect(view.container.querySelector(".rt-edge-hover")).toBeTruthy();
  vi.useRealTimers();
});

it("keeps explicit pins in All without restoring old tasks refreshed by a source", () => {
  const old = new Date(now - 10 * DAY).toISOString();
  const cards = [
    card("1", "busy", live),
    card("late", "closed-late", {
      progress: "completed",
      progressUpdated: new Date(now - 2 * DAY).toISOString(),
      updated: new Date(now - DAY).toISOString(),
    }),
    card("archived", "archive-task", { progress: "completed", progressUpdated: old, updated: old }),
    card("gone", "archive-group", { progress: "completed", progressUpdated: old, updated: old }),
  ];
  localStorage.setItem(
    ROUTE_VIEW_KEY,
    JSON.stringify({
      scope: "all",
      pins: {
        tasks: [JSON.stringify(["work", "archived"])],
        groups: [JSON.stringify(["work", "archive-group"])],
      },
    }),
  );
  const view = render(board(cards));
  expect(screen.queryByRole("heading", { name: "Group closed-late" })).toBeNull();
  for (const name of ["Group archive-task", "Group archive-group"])
    expect(screen.getByRole("heading", { name })).toBeTruthy();
  for (const uid of ["archived", "gone"])
    expect(view.container.querySelector(`.rt-stop[data-route-task="${uid}"]`)).toBeTruthy();
});

it("keeps a focused connector's highlight and tooltip on the current data", () => {
  const recent = new Date(now - DAY).toISOString();
  const linked = (title: string, extra: BoardTask[] = [], related = true) => [
    card("x", "busy", {
      ...live,
      ...(related && { relatedTo: { y: { relation: { parent: true } } } }),
    }),
    card("y", "recent", { title, updated: recent }),
    ...extra,
  ];
  const view = render(board(linked("Card y")));
  fireEvent.focus(view.container.querySelector(".rt-edge-hit")!);
  expect(screen.getByRole("tooltip").textContent).toContain("Card y");
  // Same identities; a finished card ahead of x moves its station, so the connector path changes.
  const earlier = card("w", "busy", {
    progress: "completed",
    progressUpdated: new Date(now - 3_600_000).toISOString(),
  });
  view.rerender(board(linked("Renamed y", [earlier])));
  expect(screen.getByRole("tooltip").textContent).toContain("Renamed y");
  const current = view.container.querySelector(".rt-svg:not(.rt-highlights) .rt-connection")!;
  expect(view.container.querySelector(".rt-highlights .rt-connection")?.getAttribute("d")).toBe(
    current.getAttribute("d"),
  );
  view.rerender(board(linked("Renamed y", [earlier], false)));
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(view.container.querySelector(".rt-highlights")).toBeNull();
  expect(view.container.querySelector(".rt-edge-hover")).toBeNull();
});

it("drops a hub highlight on a mode switch and once its station leaves the map", () => {
  const hubbed = (extra: Partial<BoardTask> = {}) => [
    card("h", "busy", {
      ...live,
      "omnigent.ai:sourceDisplay": {
        version: 1,
        hub: { scope: "explicit", members: [{ source: "work", uid: "m" }] },
      } as BoardTask["omnigent.ai:sourceDisplay"],
      ...extra,
    }),
    card("m", "recent", { updated: new Date(now - DAY).toISOString() }),
  ];
  const view = render(board(hubbed()));
  const highlight = () => view.container.querySelector(".rt-highlights");
  fireEvent.focus(view.container.querySelector(".rt-hub-badge")!);
  expect(highlight()).toBeTruthy();
  fireEvent.click(screen.getByRole("radio", { name: "By time" }));
  expect(highlight()).toBeNull();
  fireEvent.focus(view.container.querySelector(".rt-hub-badge")!);
  expect(highlight()).toBeTruthy();
  // Still a hub in the data, but closed long ago: its station leaves the map.
  const old = new Date(now - 10 * DAY).toISOString();
  view.rerender(
    board(
      hubbed({
        progress: "completed",
        progressUpdated: old,
        updated: old,
        "omnigent.ai:workedBy": [],
      }),
    ),
  );
  expect(view.container.querySelector('.rt-stop[data-route-task="h"]')).toBeNull();
  expect(highlight()).toBeNull();
});

it("does not let a delayed connector hover land after a refresh replaced its relation", () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const linked = (relation: Record<string, boolean>) => [
    card("x", "busy", { ...live, relatedTo: { y: { relation } } }),
    card("y", "recent", { updated: new Date(now - DAY).toISOString() }),
  ];
  const view = render(board(linked({ parent: true })));
  const edge = view.container.querySelector(".rt-edge-hit")!;
  fireEvent.mouseEnter(edge);
  view.rerender(board(linked({ "omnigent.ai:depends-on": true })));
  expect(view.container.querySelector(".rt-edge-hit")).toBe(edge);
  act(() => vi.advanceTimersByTime(200));
  expect(screen.queryByRole("tooltip")).toBeNull();
  // The old relation coming back must not revive a hover nobody rests on.
  view.rerender(board(linked({ parent: true })));
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(view.container.querySelector(".rt-edge-hover")).toBeNull();
  vi.useRealTimers();
});

function withPhoneMapWidth<T>(run: () => T): T {
  const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  const spy = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    if (this.classList.contains("rt-map")) return 336;
    return original?.get ? original.get.call(this) : 0;
  });
  try {
    return run();
  } finally {
    spy.mockRestore();
  }
}

const jsdomLabelHalf = (text: string, size: number, pad: number) =>
  Math.ceil([...text].reduce((n, ch) => n + size * (ch.charCodeAt(0) > 127 ? 1 : 0.56), 0) / 2) +
  pad;

it("omits right-edge clipped Tomorrow tick at midday on a 390px phone axis", () => {
  const midday = new Date(2026, 11, 27, 12, 56, 0).getTime();
  vi.spyOn(Date, "now").mockReturnValue(midday);
  withPhoneMapWidth(() => {
    const view = render(board(tasks, "/", { mode: "time", now: midday }));
    const axis = view.container.querySelector(".rt-axis")!;
    const labels = Array.from(axis.querySelectorAll("span:not(.rt-now-chip)")).map((el) =>
      el.textContent?.trim(),
    );
    expect(labels).toContain("Today");
    expect(labels).not.toContain("Tomorrow");
    const nowChip = axis.querySelector<HTMLElement>(".rt-now-chip")!;
    const nowText = nowChip.textContent?.trim() ?? "";
    const nowLeft = Number.parseFloat(nowChip.style.left);
    const nowHalf = jsdomLabelHalf(nowText, 12, 9);
    expect(nowLeft - nowHalf).toBeGreaterThanOrEqual(0);
    expect(nowLeft + nowHalf).toBeLessThanOrEqual(336);
  });
});

it("keeps early-morning phone axis ticks inside bounds and clear of the now chip", () => {
  const early = new Date(2026, 11, 27, 0, 30, 0).getTime();
  vi.spyOn(Date, "now").mockReturnValue(early);
  withPhoneMapWidth(() => {
    const view = render(board(tasks, "/", { mode: "time", now: early }));
    const axis = view.container.querySelector(".rt-axis")!;
    const nowChip = axis.querySelector<HTMLElement>(".rt-now-chip")!;
    const nowLeft = Number.parseFloat(nowChip.style.left);
    const nowHalf = jsdomLabelHalf(nowChip.textContent?.trim() ?? "", 12, 9);
    for (const tick of axis.querySelectorAll<HTMLElement>("span:not(.rt-now-chip)")) {
      const pos = Number.parseFloat(tick.style.left);
      const half = jsdomLabelHalf(tick.textContent?.trim() ?? "", 12, 6);
      expect(pos - half).toBeGreaterThanOrEqual(0);
      expect(pos + half).toBeLessThanOrEqual(336);
      expect(Math.abs(pos - nowLeft)).toBeGreaterThanOrEqual(nowHalf + half + 4);
    }
  });
});

it("keeps phone axis ticks clear of the back-to-now button when panned past now", () => {
  const midday = new Date(2026, 11, 27, 12, 56, 0).getTime();
  vi.spyOn(Date, "now").mockReturnValue(midday);
  const olderTask = card("old", "busy", {
    updated: new Date(midday - 5 * DAY).toISOString(),
  });
  withPhoneMapWidth(() => {
    const view = render(board([...tasks, olderTask], "/", { mode: "time", now: midday }));
    const map = view.container.querySelector<HTMLElement>(".rt-map")!;
    for (let step = 0; step < 12; step++) {
      if (view.container.querySelector(".rt-back-now")) break;
      fireEvent.keyDown(map, { key: "ArrowLeft" });
    }
    const backNow = view.container.querySelector<HTMLElement>(".rt-back-now");
    expect(backNow).toBeTruthy();
    const reserve = Math.ceil(jsdomLabelHalf(backNow!.textContent?.trim() ?? "", 13, 0) * 2) + 34;
    const axis = view.container.querySelector(".rt-axis")!;
    for (const tick of axis.querySelectorAll<HTMLElement>("span")) {
      const pos = Number.parseFloat(tick.style.left);
      const half = jsdomLabelHalf(tick.textContent?.trim() ?? "", 12, 6);
      expect(pos - half).toBeGreaterThanOrEqual(0);
      expect(pos + half).toBeLessThanOrEqual(336 - reserve);
    }
  });
});

function withMapWidth<T>(width: number, run: () => T): T {
  const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  const spy = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    if (this.classList.contains("rt-map")) return width;
    return original?.get ? original.get.call(this) : 0;
  });
  try {
    return run();
  } finally {
    spy.mockRestore();
  }
}

it("separates overview SVG ticks from the window, isolates axis track from back-to-now, and sizes collapsed lanes", () => {
  const midday = new Date(2026, 11, 27, 12, 56, 0).getTime();
  vi.spyOn(Date, "now").mockReturnValue(midday);
  const olderTask = card("old", "busy", {
    updated: new Date(midday - 5 * DAY).toISOString(),
  });
  withPhoneMapWidth(() => {
    const view = render(board([...tasks, olderTask], "/", { mode: "time", now: midday }));
    const overviewSvg = view.container.querySelector(".rt-overview svg")!;
    expect(overviewSvg.getAttribute("height")).toBe("52");
    for (const text of overviewSvg.querySelectorAll("text")) {
      expect(text.getAttribute("y")).toBe("48");
    }
    const axis = view.container.querySelector(".rt-axis")!;
    const track = axis.querySelector(":scope > .rt-axis-track")!;
    expect(track).toBeTruthy();
    expect(track.querySelector(":scope > .rt-now-chip")).toBeTruthy();
    const map = view.container.querySelector<HTMLElement>(".rt-map")!;
    for (let step = 0; step < 12; step++) {
      if (view.container.querySelector(".rt-back-now")) break;
      fireEvent.keyDown(map, { key: "ArrowLeft" });
    }
    expect(axis.querySelector(":scope > .rt-back-now")).toBeTruthy();
    expect(track.querySelector(".rt-back-now")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    const collapsedLane = view.container.querySelector<HTMLElement>(".rt-lane.rt-source")!;
    expect(collapsedLane.style.height).toBe("92px");
    fireEvent.click(screen.getByRole("button", { name: "12h" }));
    const overviewWin = view.container.querySelector<HTMLElement>(".rt-overview-window")!;
    expect(Number.parseFloat(overviewWin.style.width)).toBeGreaterThanOrEqual(24);
  });
  cleanup();
  withMapWidth(1042, () => {
    const view = render(board([...tasks, olderTask], "/", { mode: "time", now: midday }));
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    const collapsedLane = view.container.querySelector<HTMLElement>(".rt-lane.rt-source")!;
    expect(["58px", "64px"]).toContain(collapsedLane.style.height);
  });
});
